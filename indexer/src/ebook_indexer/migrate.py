"""One-off migration of the local library into S3 and the manifest, with ETag parity checks."""
import hashlib
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from botocore.exceptions import ClientError

from .covers import thumbnail_webp
from .group import book_id, normalize_name
from .hashes import HashCache
from .ingest import upload_extra_args
from .jsonio import read_json_or
from .manifest import (
    MANIFEST_KEY,
    Manifest,
    ManifestConflict,
    ManifestEntry,
    cover_key,
    meta_to_dict,
    save_manifest,
)
from .pipeline import records_from_disk

PART_SIZE = 8 * 1024 * 1024
_IGNORED = {"generatedAt"}


def expected_etag(path: Path, part_size: int = PART_SIZE) -> str:
    """The ETag S3 reports for a boto3 upload of `path` with default TransferConfig."""
    size = path.stat().st_size
    if size < part_size:
        h = hashlib.md5()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    digests = []
    with path.open("rb") as fh:
        while chunk := fh.read(part_size):
            digests.append(hashlib.md5(chunk).digest())
    return hashlib.md5(b"".join(digests)).hexdigest() + f"-{len(digests)}"


@dataclass
class ParityReport:
    matched: int = 0
    uploaded: list[str] = field(default_factory=list)  # in S3 after apply (or would be)
    mismatched_reuploaded: list[str] = field(default_factory=list)
    extra_in_s3: list[str] = field(default_factory=list)


def _list_books(s3, bucket: str) -> dict[str, tuple[int, str]]:
    found: dict[str, tuple[int, str]] = {}
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": "books/"}
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            found[obj["Key"]] = (obj["Size"], obj["ETag"].strip('"'))
        if not resp.get("IsTruncated"):
            return found
        token = resp["NextContinuationToken"]


def _manifest_exists(s3, bucket: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=MANIFEST_KEY)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise
    return True


class EmptyScan(Exception):
    """The library scan found no books: a wrong library_root must never write an empty manifest."""


def migrate(root: Path, s3, bucket: str, hash_cache: HashCache, today: str, apply: bool,
            added_path: Path | None = None) -> ParityReport:
    if _manifest_exists(s3, bucket):
        if apply:  # fail before moving any data
            raise ManifestConflict(f"s3://{bucket}/{MANIFEST_KEY} already exists; refusing to overwrite")
        print("note: a manifest already exists; --apply will refuse", file=sys.stderr)
    added = read_json_or(added_path, {}) if added_path else {}

    manifest = Manifest()
    covers: dict[str, bytes] = {}
    local: dict[str, Path] = {}
    for rec in records_from_disk(root, hash_cache, extract_all=True):
        f, meta = rec.file, rec.meta
        if rec.sha256 is None:
            raise RuntimeError(f"cannot hash {f.rel_path}; migration needs every file's sha256")
        bid = book_id(f.bundle, normalize_name(PurePosixPath(f.rel_path).name))
        thumb = thumbnail_webp(meta.cover) if meta.cover else None
        meta.cover = thumb
        if thumb:
            covers[rec.sha256] = thumb
        key = f"books/{f.rel_path}"
        manifest.entries[f.rel_path] = ManifestEntry(
            id=bid, kind="book", bundle=f.bundle, rel_path=f.rel_path, format=f.format,
            size=f.size, sha256=rec.sha256, s3_key=key,
            added_at=added.get(bid, today), updated_at=None, meta=meta_to_dict(meta))
        local[key] = f.path

    if not manifest.entries:
        raise EmptyScan(f"no books found under {root}; check library_root")

    report = ParityReport()
    remote = _list_books(s3, bucket)
    for n, key in enumerate(sorted(local), 1):
        if n % 100 == 0:
            print(f"parity: {n}/{len(local)} files", file=sys.stderr)
        path = local[key]
        rel_path = key[len("books/"):]
        got = remote.get(key)
        if got is None:
            report.uploaded.append(rel_path)
        elif got != (path.stat().st_size, expected_etag(path)):
            report.mismatched_reuploaded.append(rel_path)
        else:
            report.matched += 1
            continue
        if apply:
            s3.upload_file(Filename=str(path), Bucket=bucket, Key=key,
                           ExtraArgs=upload_extra_args(manifest.entries[rel_path].sha256))
    report.extra_in_s3 = sorted(set(remote) - set(local))

    if apply:
        for sha, thumb in covers.items():
            s3.put_object(Bucket=bucket, Key=cover_key(sha), Body=thumb, ContentType="image/webp")
        save_manifest(s3, bucket, manifest)  # IfNoneMatch="*": never overwrites a manifest
    return report


def _cover_state(book: dict) -> bool:
    return bool(book.get("coverUrl"))


def diff_catalogs(a: dict, b: dict) -> list[str]:
    """Human-readable differences between two catalog dicts (generatedAt and cover URLs ignored)."""
    diffs = []
    ba = {x["id"]: x for x in a.get("books", [])}
    bb = {x["id"]: x for x in b.get("books", [])}
    for bid in sorted(ba.keys() - bb.keys()):
        diffs.append(f"{bid}: only in first ({ba[bid].get('title')})")
    for bid in sorted(bb.keys() - ba.keys()):
        diffs.append(f"{bid}: only in second ({bb[bid].get('title')})")
    for bid in sorted(ba.keys() & bb.keys()):
        x, y = ba[bid], bb[bid]
        for name in sorted((x.keys() | y.keys()) - _IGNORED):
            if name == "coverUrl":
                if _cover_state(x) != _cover_state(y):
                    diffs.append(f"{bid}: coverUrl presence differs "
                                 f"({_cover_state(x)} vs {_cover_state(y)})")
            elif x.get(name) != y.get(name):
                diffs.append(f"{bid}: {name} differs: {x.get(name)!r} vs {y.get(name)!r}")
    for name in sorted((a.keys() | b.keys()) - _IGNORED - {"books"}):
        if a.get(name) != b.get(name):
            diffs.append(f"{name} differs: {a.get(name)!r} vs {b.get(name)!r}")
    return diffs
