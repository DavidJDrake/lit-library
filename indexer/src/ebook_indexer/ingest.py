"""Inbox ingest: upload, verify, record in the manifest, and only then delete locally."""
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from botocore.exceptions import ClientError

from .covers import thumbnail_webp
from .group import book_id, normalize_name
from .manifest import (
    Manifest,
    ManifestConflict,
    ManifestEntry,
    cover_key,
    meta_to_dict,
    save_manifest,
)
from .models import ExtractedMeta, ScannedFile
from .pipeline import extract_file
from .scan import scan_library


def upload_extra_args(sha256: str) -> dict:
    return {"StorageClass": "INTELLIGENT_TIERING", "ChecksumAlgorithm": "SHA256",
            "Metadata": {"sha256": sha256}}


@dataclass
class IngestReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    duplicates: list[tuple[str, str]] = field(default_factory=list)  # (inbox, existing)
    likely_replacements: list[tuple[str, str]] = field(default_factory=list)  # (new, existing)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (rel_path, reason)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _title_key(title: str | None, rel_path: str) -> str:
    return normalize_name(title if title else PurePosixPath(rel_path).stem)


def _likely_replacement(manifest: Manifest, f: ScannedFile, meta: ExtractedMeta) -> str | None:
    key = _title_key(meta.title, f.rel_path)
    if not key:
        return None
    for e in manifest.entries.values():
        if e.rel_path == f.rel_path or e.bundle != f.bundle or e.format != f.format:
            continue
        if _title_key(e.meta.get("title"), e.rel_path) == key:
            return e.rel_path
    return None


def _verify(s3, bucket: str, key: str, size: int, sha256: str) -> None:
    head = s3.head_object(Bucket=bucket, Key=key)
    if head["ContentLength"] != size:
        raise ValueError(f"size mismatch: uploaded {head['ContentLength']}, expected {size}")
    got = (head.get("Metadata") or {}).get("sha256")
    if got != sha256:
        raise ValueError(f"sha256 metadata mismatch: {got!r} != {sha256!r}")


def _s3_copy_is_current(s3, bucket: str, entry: ManifestEntry) -> bool:
    """True when the entry's S3 object exists with the right size (and sha256 metadata if set).

    Only a 404 (or a size/sha mismatch) means "not current"; any other error propagates.
    """
    try:
        head = s3.head_object(Bucket=bucket, Key=entry.s3_key)
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status == 404 or exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise
    if head["ContentLength"] != entry.size:
        return False
    got = (head.get("Metadata") or {}).get("sha256")
    return got is None or got == entry.sha256


def _remove_empty_dirs(root: Path) -> None:
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        if Path(dirpath) == root:
            continue
        try:
            os.rmdir(dirpath)  # only succeeds when empty
        except OSError:
            pass


def _safe_unlink(inbox: Path, rel_path: str) -> None:
    """Unlink inbox/rel_path itself (never a symlink target), and only inside the inbox."""
    path = inbox / rel_path
    if path.is_symlink() or not path.resolve().is_relative_to(inbox.resolve()):
        raise ValueError(f"refusing to delete outside the inbox: {rel_path}")
    path.unlink()


def ingest_inbox(inbox: Path, s3, bucket: str, manifest: Manifest, today: str) -> IngestReport:
    report = IngestReport()
    # Books only: a model with the same bytes is not this file's entry, and healing one as a book
    # would rewrite it as kind="book".
    by_sha = {e.sha256: e for e in manifest.entries.values() if e.kind == "book"}
    for f in scan_library(inbox):
        link = inbox / f.rel_path
        if link.is_symlink() or link.resolve() != f.path:
            report.failed.append((f.rel_path, "symlink: not ingested"))
            continue
        try:
            sha = _sha256_file(f.path)
            dup = by_sha.get(sha)
            if dup is not None and _s3_copy_is_current(s3, bucket, dup):
                report.duplicates.append((f.rel_path, dup.rel_path))
                _safe_unlink(inbox, f.rel_path)
                continue
            # A known sha whose S3 copy is gone or wrong: heal it by re-uploading to the
            # entry's own key and treating this file as an update of that entry.
            target_rel = dup.rel_path if dup is not None else f.rel_path
            key = dup.s3_key if dup is not None else f"books/{f.rel_path}"
            bundle = dup.bundle if dup is not None else f.bundle
            existing = manifest.entries.get(target_rel)
            if existing is not None and existing.kind != "book":
                raise ValueError(f"{target_rel} collides with a non-book manifest entry")
            new_id = book_id(bundle, normalize_name(PurePosixPath(target_rel).name))
            clash = next((e.rel_path for e in manifest.entries.values()
                          if e.id == new_id and e.kind != "book"), None)
            if clash is not None:
                raise ValueError(f"id collides with {clash}")

            meta = extract_file(f)
            meta.cover = thumbnail_webp(meta.cover) if meta.cover else None
            s3.upload_file(Filename=str(f.path), Bucket=bucket, Key=key,
                           ExtraArgs=upload_extra_args(sha))
            _verify(s3, bucket, key, f.size, sha)
            if meta.cover is not None:
                s3.put_object(Bucket=bucket, Key=cover_key(sha), Body=meta.cover,
                              ContentType="image/webp")

            previous = manifest.entries.get(target_rel)
            replacing = None if previous else _likely_replacement(manifest, f, meta)
            entry = ManifestEntry(
                id=new_id,
                kind="book", bundle=bundle, rel_path=target_rel, format=f.format,
                size=f.size, sha256=sha, s3_key=key,
                added_at=previous.added_at if previous else today,
                updated_at=today if previous else None,
                meta=meta_to_dict(meta),
            )
            manifest.entries[target_rel] = entry
            try:
                save_manifest(s3, bucket, manifest)
            except Exception:
                # Not recorded: put the in-memory manifest back so later files see the truth.
                if previous:
                    manifest.entries[target_rel] = previous
                else:
                    del manifest.entries[target_rel]
                raise
        except ManifestConflict:
            raise
        except Exception as exc:
            report.failed.append((f.rel_path, f"{type(exc).__name__}: {exc}"))
            continue

        if previous:
            by_sha.pop(previous.sha256, None)
            report.updated.append(target_rel)
        else:
            report.added.append(f.rel_path)
        by_sha[sha] = entry
        if replacing:
            report.likely_replacements.append((f.rel_path, replacing))
        _safe_unlink(inbox, f.rel_path)  # only after save_manifest succeeded
    _remove_empty_dirs(inbox)
    return report
