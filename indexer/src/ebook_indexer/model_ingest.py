"""Models inbox ingest: upload 3D-print model sets, record them in the manifest, then delete locally.

Layout: <inbox>/<collection>/<set>.zip or <inbox>/<collection>/<set>/ (a folder set), with an
optional sidecar image <inbox>/<collection>/<set>.(jpg|jpeg|png|webp).
Order per set: build ZIP, hash, preview, upload, verify, upload preview, save manifest, delete.
"""
import os
import shutil
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from .covers import thumbnail_webp
from .group import book_id, normalize_name
from .ingest import _remove_empty_dirs, _s3_copy_is_current, _safe_unlink, _sha256_file, _verify, upload_extra_args
from .manifest import Manifest, ManifestConflict, ManifestEntry, cover_key, save_manifest
from .model_preview import IMAGE_EXTS, MODEL_EXTS, pick_preview
from .pipeline import prettify

STAGING = ".staging"
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)
_JUNK_NAMES = {".DS_Store", "__MACOSX", "Thumbs.db"}


@dataclass
class ModelIngestReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    duplicates: list[tuple[str, str]] = field(default_factory=list)  # (inbox, existing)
    previews_updated: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)


def model_rel_path(collection: str, set_name: str) -> str:
    return f"models/{collection}/{set_name}.zip"


def _is_junk(name: str) -> bool:
    return name in _JUNK_NAMES or name.startswith("._")


def _build_zip(folder: Path, dest: Path) -> dict[str, tuple[int, int]]:
    """Deterministic ZIP of a folder: sorted members, fixed timestamps, no symlinks, no junk."""
    members: list[tuple[str, Path]] = []
    stats: dict[str, tuple[int, int]] = {}
    for dirpath, dirs, files in os.walk(folder, followlinks=False):
        dirs[:] = [d for d in dirs if not _is_junk(d) and not (Path(dirpath) / d).is_symlink()]
        for name in files:
            p = Path(dirpath) / name
            if _is_junk(name) or p.is_symlink() or not p.is_file():
                continue
            arc = p.relative_to(folder).as_posix()
            st = p.stat()
            stats[arc] = (st.st_size, st.st_mtime_ns)
            members.append((arc, p))
    members.sort(key=lambda m: m[0])
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for arc, p in members:
            zi = zipfile.ZipInfo(arc, date_time=_ZIP_DATE)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            with open(p, "rb") as src, zf.open(zi, "w", force_zip64=True) as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
    return stats


def _zip_parts(zip_path: Path) -> tuple[int, list[str]]:
    exts = []
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            parts = PurePosixPath(name).parts
            if name.endswith("/") or any(_is_junk(p) for p in parts):
                continue
            ext = PurePosixPath(name).suffix.lower()
            if ext in MODEL_EXTS:
                exts.append(ext)
    return len(exts), sorted(set(exts))


def _safe_rmtree(inbox: Path, path: Path) -> None:
    if path.is_symlink() or not path.resolve().is_relative_to(inbox.resolve()):
        raise ValueError(f"refusing to delete outside the inbox: {path}")
    shutil.rmtree(path)  # never follows symlinks; unlinks any it finds


def _delete_folder_set(inbox: Path, folder: Path, coll: str, set_name: str,
                       zipped: dict[str, tuple[int, int]]) -> None:
    """Move the folder aside atomically, confirm it holds only what was zipped, then remove it.

    A failed removal leaves a half-deleted tree under .staging (never scanned), not a set-shaped folder.
    """
    if folder.is_symlink() or not folder.resolve().is_relative_to(inbox.resolve()):
        raise ValueError(f"refusing to delete outside the inbox: {folder}")
    aside = inbox / STAGING / coll / f"{set_name}.deleting"
    n = 0
    while aside.exists() or aside.is_symlink():
        n += 1
        aside = inbox / STAGING / coll / f"{set_name}.deleting{n}"
    aside.parent.mkdir(parents=True, exist_ok=True)
    os.rename(folder, aside)
    try:
        changed = False
        for dirpath, dirs, files in os.walk(aside, followlinks=False):
            dirs[:] = [d for d in dirs if not _is_junk(d)]
            for name in files:
                p = Path(dirpath) / name
                if _is_junk(name) or p.is_symlink():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    changed = True  # vanished or unreadable: not what was zipped
                    continue
                if zipped.get(p.relative_to(aside).as_posix()) != (st.st_size, st.st_mtime_ns):
                    changed = True
        if not changed:
            try:
                shutil.rmtree(aside)
            except Exception as exc:
                raise OSError(f"could not finish deleting; leftovers are in {aside}: {exc}") from exc
            return
    except OSError as exc:
        if "leftovers are in" in str(exc):
            raise
        err: Exception = exc
    else:
        err = ValueError("folder changed during ingest")
    # Put it back so nothing is stranded: original path, else <set>.recovered[N].
    dest = folder
    n = 0
    while dest.exists() or dest.is_symlink():
        n += 1
        dest = folder.with_name(f"{set_name}.recovered" + (str(n) if n > 1 else ""))
    try:
        os.rename(aside, dest)
    except OSError as exc2:
        raise OSError(f"{err}; could not move files back, they are in {aside}: {exc2}") from exc2
    if dest == folder:
        raise ValueError(f"{err}; left in place")
    raise ValueError(f"{err}; original path was taken, files are now in {dest}")


def _delete_local(inbox: Path, path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        _safe_rmtree(inbox, path)
    else:
        _safe_unlink(inbox, path.relative_to(inbox).as_posix())


def _save_with_rollback(s3, bucket: str, manifest: Manifest, rel: str, entry: ManifestEntry,
                        previous: ManifestEntry | None) -> None:
    manifest.entries[rel] = entry
    try:
        save_manifest(s3, bucket, manifest)
    except Exception:
        if previous:
            manifest.entries[rel] = previous
        else:
            del manifest.entries[rel]
        raise


def _apply_preview(s3, bucket: str, manifest: Manifest, entry: ManifestEntry, webp: bytes) -> None:
    s3.put_object(Bucket=bucket, Key=cover_key(entry.sha256), Body=webp, ContentType="image/webp")
    updated = replace(entry, meta={**entry.meta, "has_cover": True})
    _save_with_rollback(s3, bucket, manifest, entry.rel_path, updated, entry)


def _sidecar_for(files: dict[str, Path], set_name: str) -> Path | None:
    for ext in sorted(IMAGE_EXTS):
        for name, p in files.items():
            if p.stem == set_name and p.suffix.lower() == ext and not p.is_symlink():
                return p
    return None


def ingest_models(inbox: Path, s3, bucket: str, manifest: Manifest, today: str) -> ModelIngestReport:
    report = ModelIngestReport()
    by_sha = {e.sha256: e for e in manifest.entries.values() if e.kind == "model"}

    def fail(path: Path, reason: str) -> None:
        report.failed.append((path.relative_to(inbox).as_posix(), reason))

    def delete_set(set_path: Path, coll: str, set_name: str, zipped) -> None:
        if zipped is not None:
            _delete_folder_set(inbox, set_path, coll, set_name, zipped)
        else:
            _delete_local(inbox, set_path)

    def process_set(coll: str, set_path: Path, set_name: str, sidecar: Path | None) -> None:
        rel = model_rel_path(coll, set_name)
        shown = set_path.relative_to(inbox).as_posix()
        is_folder = set_path.is_dir()
        zipped: dict[str, tuple[int, int]] = {}
        previous = None
        staged = inbox / STAGING / coll / f"{set_name}.zip"
        try:
            if is_folder:
                zipped = _build_zip(set_path, staged)
                zip_path = staged
            else:
                zip_path = set_path
            sha = _sha256_file(zip_path)
            size = zip_path.stat().st_size
            dup = by_sha.get(sha)
            if dup is not None and _s3_copy_is_current(s3, bucket, dup):
                report.duplicates.append((shown, dup.rel_path))
                if sidecar is not None:
                    _preview_only(coll, sidecar, dup)
                delete_set(set_path, coll, set_name, zipped if is_folder else None)
                return
            target = dup.rel_path if dup is not None else rel
            key = dup.s3_key if dup is not None else rel
            previous = manifest.entries.get(target)
            if previous is not None and previous.kind != "model":
                previous = None
                raise ValueError(f"{target} collides with a non-model manifest entry")
            part_count, file_types = _zip_parts(zip_path)  # also rejects a corrupt ZIP

            webp = None
            sidecar_ok = False
            if sidecar is not None:
                try:
                    sidecar_ok = thumbnail_webp(sidecar.read_bytes()) is not None
                except Exception:
                    sidecar_ok = False
            try:
                webp = pick_preview(zip_path, set_name, sidecar if sidecar_ok else None)
            except Exception:
                webp = None

            s3.upload_file(Filename=str(zip_path), Bucket=bucket, Key=key,
                           ExtraArgs=upload_extra_args(sha))
            _verify(s3, bucket, key, size, sha)
            if webp is not None:
                s3.put_object(Bucket=bucket, Key=cover_key(sha), Body=webp,
                              ContentType="image/webp")
            entry = ManifestEntry(
                id=previous.id if previous else book_id(coll, normalize_name(set_name)),
                kind="model", bundle=previous.bundle if previous else coll,
                rel_path=target, format="zip", size=size, sha256=sha, s3_key=key,
                added_at=previous.added_at if previous else today,
                updated_at=today if previous else None,
                meta={"title": previous.meta.get("title") or prettify(set_name) if previous
                      else prettify(set_name), "has_cover": webp is not None,
                      "part_count": part_count, "file_types": file_types},
            )
            _save_with_rollback(s3, bucket, manifest, target, entry, previous)
        except ManifestConflict:
            raise
        except Exception as exc:
            fail(set_path, f"{type(exc).__name__}: {exc}")
            return
        finally:
            if is_folder:
                staged.unlink(missing_ok=True)

        if previous:
            by_sha.pop(previous.sha256, None)
            report.updated.append(target)
        else:
            report.added.append(shown)
        by_sha[sha] = entry
        try:
            delete_set(set_path, coll, set_name, zipped if is_folder else None)
            if sidecar is not None:
                if sidecar_ok and webp is not None:
                    _safe_unlink(inbox, sidecar.relative_to(inbox).as_posix())
                elif not sidecar_ok:
                    fail(sidecar, "sidecar image unreadable")
        except Exception as exc:
            fail(set_path, f"{type(exc).__name__}: {exc}")

    def _preview_only(coll: str, image: Path, entry: ManifestEntry) -> bool:
        try:
            webp = thumbnail_webp(image.read_bytes())
            if webp is None:
                raise ValueError("unreadable image")
            _apply_preview(s3, bucket, manifest, entry, webp)
            _safe_unlink(inbox, image.relative_to(inbox).as_posix())
        except ManifestConflict:
            raise
        except Exception as exc:
            fail(image, f"{type(exc).__name__}: {exc}")
            return False
        report.previews_updated.append(entry.rel_path)
        return True

    for top in sorted(inbox.iterdir(), key=lambda p: p.name):
        if top.name == STAGING or _is_junk(top.name):
            continue
        if top.is_symlink():
            fail(top, "symlink: not ingested")
            continue
        if not top.is_dir():
            fail(top, "not a set")
            continue
        coll = top.name
        children = {p.name: p for p in sorted(top.iterdir(), key=lambda p: p.name)
                    if not _is_junk(p.name)}
        set_names = set()
        set_items: set[str] = set()  # children that are sets (decided before any are deleted)
        for name, p in children.items():
            if p.is_symlink():
                fail(p, "symlink: not ingested")
            elif p.is_dir():
                set_names.add(name)
                set_items.add(name)
            elif p.suffix.lower() == ".zip":
                set_names.add(p.stem)
                set_items.add(name)
        handled: set[str] = set()
        for name, p in children.items():
            if name not in set_items:
                continue
            set_name = name if p.is_dir() else p.stem
            if set_name in handled:
                fail(p, "duplicate set name in collection")
                continue
            handled.add(set_name)
            sidecar = _sidecar_for(children, set_name)
            process_set(coll, p, set_name, sidecar)
        for name, p in children.items():
            if p.is_symlink() or name in set_items:
                continue
            if p.suffix.lower() in IMAGE_EXTS:
                if p.stem in set_names:
                    continue  # sidecar of a set: handled (or left) with that set
                entry = manifest.entries.get(model_rel_path(coll, p.stem))
                if entry is not None and entry.kind == "model":
                    _preview_only(coll, p, entry)
                    continue
            fail(p, "not a set")
    _remove_empty_dirs(inbox)
    return report
