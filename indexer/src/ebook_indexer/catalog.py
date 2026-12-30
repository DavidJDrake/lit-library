import json
from datetime import datetime, timezone
from pathlib import Path

from .models import Book


def build_catalog(books: list[Book], covers_by_id: dict[str, bytes]) -> dict:
    """The catalog.json content as a dict; books with a cover get their cover_url set."""
    for book in books:
        if covers_by_id.get(book.id):
            book.cover_url = f"/covers/{book.id}.webp"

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
    for book in books:
        thumb = covers_by_id.get(book.id)
        if thumb:
            (covers_dir / f"{book.id}.webp").write_bytes(thumb)
    data = build_catalog(books, covers_by_id)
    catalog_path = out_dir / "catalog.json"
    catalog_path.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return catalog_path
