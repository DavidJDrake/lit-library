"""Catalogue items for 3D-print model sets, built from the manifest's kind="model" entries."""
import sys
from collections.abc import Callable
from pathlib import Path

from .categorize import load_overrides
from .manifest import Manifest
from .models import Book, BookFormat

MODEL_TYPES = ("Miniatures", "Terrain", "Props", "Other")
_FIELDS = ("title", "creator", "source", "scale", "supported", "type")


def _checked(name: str, value):
    """The override value in the shape the catalogue promises, or None when it can't be used."""
    if name in ("title", "source", "scale"):
        # bool is an int subclass, but "True" is never a meant title
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return str(value)
        return None
    if name == "creator":
        if isinstance(value, str) or (
                isinstance(value, list) and value and all(isinstance(v, str) for v in value)):
            return value
        return None
    if name == "supported":
        return value if isinstance(value, bool) else None
    if name == "type":
        return value if isinstance(value, str) and value in MODEL_TYPES else None
    return None


def _apply(fields: dict, overrides: dict, who: str) -> None:
    for name, value in overrides.items():
        if name not in _FIELDS:
            continue
        checked = _checked(name, value)
        if checked is None:
            print(f"warning: models-overrides: ignoring {name} {value!r} for {who}", file=sys.stderr)
            continue
        fields[name] = checked


def build_models(manifest: Manifest, overrides_path: Path, added: dict[str, str],
                 load_cover: Callable[[str], bytes | None]) -> tuple[list[Book], dict[str, bytes]]:
    """One Book (kind="model") per model entry, plus its preview thumbnails keyed by id.

    Each id is written into ``added`` (added[id] = added_at) so the notifier sees new models.
    Overrides come from models-overrides.yaml: a collection name applies to every set in it,
    and an item id then wins over the collection.
    """
    overrides = load_overrides(overrides_path)
    books: list[Book] = []
    covers: dict[str, bytes] = {}
    for rel_path in sorted(manifest.entries):
        e = manifest.entries[rel_path]
        if e.kind != "model":
            continue
        f: dict = {"title": e.meta.get("title") or Path(rel_path).stem, "creator": None,
                   "source": None, "scale": None, "supported": None, "type": None}
        for key in (e.bundle, e.id):
            entry = overrides.get(key)
            if isinstance(entry, dict):
                _apply(f, entry, key)
        creator = f["creator"]
        authors = [] if creator is None else [creator] if isinstance(creator, str) else list(creator)
        books.append(Book(
            id=e.id, title=f["title"], authors=authors, description=None, category="",
            subjects=[], publisher=None, bundle=e.bundle, year=None,
            formats=[BookFormat(type="zip", size=e.size, s3_key=e.s3_key, rel_path=e.rel_path)],
            cover_url=None, added_at=e.added_at, kind="model",
            model={"source": f["source"], "scale": f["scale"], "supported": f["supported"],
                   "type": f["type"], "partCount": e.meta.get("part_count"),
                   "fileTypes": e.meta.get("file_types") or []},
        ))
        if e.meta.get("has_cover"):
            thumb = load_cover(e.sha256)
            if thumb:
                covers[e.id] = thumb
        added[e.id] = e.added_at
    return books, covers
