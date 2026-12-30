import hashlib
import json

from ebook_indexer.catalog import build_catalog
from ebook_indexer.models import Book, BookFormat

# Captured from build_catalog before model items existed.
BOOK_SNAPSHOT = '{"books": [{"id": "b1", "editionId": "e1", "workId": "w1", "workLinks": ["b2"], "title": "T1", "authors": ["A"], "description": "d", "category": "Fiction", "subjects": ["x"], "publisher": "P", "bundle": "Bun", "year": 2001, "formats": [{"type": "epub", "size": 10, "s3Key": "books/Bun/t1.epub"}, {"type": "pdf", "size": 20, "s3Key": "books/Bun/t1.pdf"}], "coverUrl": "/covers/b1.webp", "addedAt": "2024-01-01"}, {"id": "b2", "editionId": "b2", "workId": "b2", "title": "T2", "authors": [], "description": null, "category": "Other/Lifestyle", "subjects": [], "publisher": null, "bundle": "Bun", "year": null, "formats": [{"type": "cbz", "size": 5, "s3Key": "books/Bun/t2.cbz"}], "coverUrl": null, "addedAt": "2024-02-02"}]}'


def _books():
    return [
        Book(id="b1", title="T1", authors=["A"], description="d", category="Fiction", subjects=["x"],
             publisher="P", bundle="Bun", year=2001,
             formats=[BookFormat("epub", 10, "books/Bun/t1.epub", "Bun/t1.epub"),
                      BookFormat("pdf", 20, "books/Bun/t1.pdf", "Bun/t1.pdf")],
             cover_url=None, added_at="2024-01-01", edition_id="e1", work_id="w1", work_links=["b2"]),
        Book(id="b2", title="T2", authors=[], description=None, category="Other/Lifestyle", subjects=[],
             publisher=None, bundle="Bun", year=None,
             formats=[BookFormat("cbz", 5, "books/Bun/t2.cbz", "Bun/t2.cbz")],
             cover_url=None, added_at="2024-02-02"),
    ]


def test_catalog_book_entries_unchanged():
    data = build_catalog(_books(), {"b1": b"x"})
    data.pop("generatedAt")
    assert json.dumps(data) == BOOK_SNAPSHOT


def test_catalog_model_entry_shape():
    m = Book(id="m1", title="Deep One", authors=["NSM"], description=None, category="", subjects=[],
             publisher=None, bundle="Lovecraft", year=None,
             formats=[BookFormat("zip", 99, "models/Lovecraft/deep.zip", "models/Lovecraft/deep.zip")],
             cover_url=None, added_at="2026-01-01", kind="model",
             model={"source": "Humble", "scale": None, "supported": True, "type": "Miniatures",
                    "partCount": 3, "fileTypes": [".stl"]})
    items = build_catalog([m], {"m1": b"x"})["books"]
    e = items[0]
    assert e["kind"] == "model"
    assert e["model"] == {"source": "Humble", "scale": None, "supported": True, "type": "Miniatures",
                          "partCount": 3, "fileTypes": [".stl"]}
    assert e["formats"] == [{"type": "zip", "size": 99, "s3Key": "models/Lovecraft/deep.zip"}]
    assert e["category"] == ""
    assert e["editionId"] == e["workId"] == e["id"] == "m1"
    assert e["coverUrl"] == f"/covers/m1-{hashlib.sha256(b'x').hexdigest()[:12]}.webp"


def _model(id="m1"):
    return Book(id=id, title="Deep One", authors=[], description=None, category="", subjects=[],
                publisher=None, bundle="L", year=None,
                formats=[BookFormat("zip", 9, f"models/L/{id}.zip", f"models/L/{id}.zip")],
                cover_url=None, added_at="2026-01-01", kind="model",
                model={"source": None, "scale": None, "supported": None, "type": None,
                       "partCount": 1, "fileTypes": []})


def test_model_cover_url_carries_the_preview_hash_and_changes_with_it():
    one = build_catalog([_model()], {"m1": b"preview one"})["books"][0]["coverUrl"]
    two = build_catalog([_model()], {"m1": b"preview two"})["books"][0]["coverUrl"]
    assert one == f"/covers/m1-{hashlib.sha256(b'preview one').hexdigest()[:12]}.webp"
    assert one != two and two.startswith("/covers/m1-")


def test_write_outputs_names_model_covers_by_hash_and_drops_stale_ones(tmp_path):
    from ebook_indexer.catalog import write_outputs
    books = _books()
    write_outputs(books + [_model("0123456789abcdef")], {"b1": b"bk", "0123456789abcdef": b"v1"}, tmp_path)
    covers = tmp_path / "covers"
    h1 = hashlib.sha256(b"v1").hexdigest()[:12]
    assert sorted(p.name for p in covers.iterdir()) == ["0123456789abcdef-" + h1 + ".webp", "b1.webp"]
    (covers / "keepme.webp").write_bytes(b"k")  # not a model-cover name: never touched
    books = _books()
    write_outputs(books + [_model("0123456789abcdef")], {"b1": b"bk", "0123456789abcdef": b"v2"}, tmp_path)
    h2 = hashlib.sha256(b"v2").hexdigest()[:12]
    assert sorted(p.name for p in covers.iterdir()) == [
        "0123456789abcdef-" + h2 + ".webp", "b1.webp", "keepme.webp"]
    data = json.loads((tmp_path / "catalog.json").read_text())
    assert data["books"][2]["coverUrl"] == f"/covers/0123456789abcdef-{h2}.webp"
    assert data["books"][0]["coverUrl"] == "/covers/b1.webp"
    books = _books()
    write_outputs(books + [_model("0123456789abcdef")], {"b1": b"bk"}, tmp_path)  # preview gone
    assert sorted(p.name for p in covers.iterdir()) == ["b1.webp", "keepme.webp"]
