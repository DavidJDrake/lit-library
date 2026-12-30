import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .models import Book


# Model previews are named <id>-<sha256(preview)[:12]>.webp: covers are cached for a year and
# CloudFront ignores query strings, so a changed preview needs a new URL. Book covers keep <id>.webp.
_MODEL_COVER = re.compile(r"[0-9a-f]{16}-[0-9a-f]{12}\.webp")


def cover_filename(book: Book, thumb: bytes) -> str:
    if book.kind == "model":
        return f"{book.id}-{hashlib.sha256(thumb).hexdigest()[:12]}.webp"
    return f"{book.id}.webp"


def build_catalog(books: list[Book], covers_by_id: dict[str, bytes]) -> dict:
    """The catalog.json content as a dict; books with a cover get their cover_url set."""
    for book in books:
        thumb = covers_by_id.get(book.id)
        if thumb:
            book.cover_url = f"/covers/{cover_filename(book, thumb)}"

    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "books": [
            {
                "id": b.id,
                "editionId": b.edition_id or b.id,
                "workId": b.work_id or b.id,
                **({"workLinks": b.work_links} if b.work_links else {}),
                "title": b.title,
                "authors": b.authors,
                "description": b.description,
                "category": b.category,
                "subjects": b.subjects,
                "publisher": b.publisher,
                "bundle": b.bundle,
                "year": b.year,
                "formats": [
                    {"type": f.type, "size": f.size, "s3Key": f.s3_key}
                    for f in b.formats
                ],
                "coverUrl": b.cover_url,
                "addedAt": b.added_at,
                **({"kind": "model", "model": b.model} if b.kind == "model" else {}),
            }
            for b in books
        ],
    }


def write_outputs(books: list[Book], covers_by_id: dict[str, bytes],
                  out_dir: Path) -> Path:
    covers_dir = out_dir / "covers"
    covers_dir.mkdir(parents=True, exist_ok=True)
    written: set[str] = set()
    for book in books:
        thumb = covers_by_id.get(book.id)
        if thumb:
            name = cover_filename(book, thumb)
            (covers_dir / name).write_bytes(thumb)
            written.add(name)
    # A superseded model preview would otherwise be re-uploaded on every publish. Only files with
    # the model-preview name shape are touched; book covers (<id>.webp) are left as they always were.
    for p in covers_dir.iterdir():
        if _MODEL_COVER.fullmatch(p.name) and p.name not in written and not p.is_symlink():
            p.unlink()
    data = build_catalog(books, covers_by_id)
    catalog_path = out_dir / "catalog.json"
    catalog_path.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return catalog_path
