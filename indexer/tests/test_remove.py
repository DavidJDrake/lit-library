import pytest

from ebook_indexer.manifest import Manifest, ManifestEntry, MANIFEST_KEY
from ebook_indexer.remove import remove_items


class FakeS3:
    def __init__(self, bucket: str = "bkt"):
        self.bucket = bucket
        self.deleted: list[dict] = []
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {
            (bucket, MANIFEST_KEY): (b"{}", '"etag-0"'),
        }
        self._n = 0

    def delete_object(self, Bucket, Key, **kw):
        assert "VersionId" not in kw, "remove must never pass VersionId"
        self.deleted.append({"Bucket": Bucket, "Key": Key, **kw})
        self.objects.pop((Bucket, Key), None)
        return {}

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kw):
        self._n += 1
        etag = f'"etag-{self._n}"'
        self.objects[(Bucket, Key)] = (Body, etag)
        return {"ETag": etag}


def entry(rel_path: str, book_id: str, fmt: str, sha: str,
          s3_key: str | None = None) -> ManifestEntry:
    return ManifestEntry(
        id=book_id, kind="book", bundle=rel_path.split("/", 1)[0],
        rel_path=rel_path, format=fmt, size=10, sha256=sha,
        s3_key=s3_key if s3_key is not None else "books/" + rel_path,
        added_at="2026-01-01T00:00:00Z", updated_at=None, meta={},
    )


def manifest_with(*entries: ManifestEntry) -> Manifest:
    return Manifest(entries={e.rel_path: e for e in entries}, etag='"etag-0"')


def test_remove_by_id_removes_all_formats():
    s3 = FakeS3()
    epub = entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64)
    pdf = entry("Bundle/PDF/Book.pdf", "id-book", "pdf", "b" * 64)
    other = entry("Bundle/EPUB/Other.epub", "id-other", "epub", "c" * 64)
    m = manifest_with(epub, pdf, other)

    removed = remove_items(s3, "bkt", m, "id-book")

    assert sorted(removed) == ["Bundle/EPUB/Book.epub", "Bundle/PDF/Book.pdf"]
    assert sorted(s3.deleted, key=lambda d: d["Key"]) == [
        {"Bucket": "bkt", "Key": "books/Bundle/EPUB/Book.epub"},
        {"Bucket": "bkt", "Key": "books/Bundle/PDF/Book.pdf"},
    ]
    assert set(m.entries) == {"Bundle/EPUB/Other.epub"}
    # manifest saved once, conditionally, with the new ETag recorded
    assert s3.objects[("bkt", MANIFEST_KEY)][1] != '"etag-0"'
    assert m.etag == s3.objects[("bkt", MANIFEST_KEY)][1]


def test_remove_by_rel_path_removes_one_file():
    s3 = FakeS3()
    epub = entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64)
    pdf = entry("Bundle/PDF/Book.pdf", "id-book", "pdf", "b" * 64)
    m = manifest_with(epub, pdf)

    removed = remove_items(s3, "bkt", m, "Bundle/PDF/Book.pdf")

    assert removed == ["Bundle/PDF/Book.pdf"]
    assert [d["Key"] for d in s3.deleted] == ["books/Bundle/PDF/Book.pdf"]
    assert set(m.entries) == {"Bundle/EPUB/Book.epub"}


def test_remove_never_passes_version_id():
    s3 = FakeS3()
    m = manifest_with(entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64))

    remove_items(s3, "bkt", m, "id-book")

    assert s3.deleted, "expected a delete call"
    for call in s3.deleted:
        assert set(call) == {"Bucket", "Key"}


def test_unknown_target_raises():
    s3 = FakeS3()
    m = manifest_with(entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64))

    with pytest.raises(KeyError):
        remove_items(s3, "bkt", m, "no-such-id")

    assert s3.deleted == []
    assert set(m.entries) == {"Bundle/EPUB/Book.epub"}


def test_key_outside_books_or_models_refused_before_any_delete():
    s3 = FakeS3()
    good = entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64)
    bad = entry("Bundle/PDF/Book.pdf", "id-book", "pdf", "b" * 64,
                s3_key="manifest/library.json")
    m = manifest_with(good, bad)

    with pytest.raises(ValueError):
        remove_items(s3, "bkt", m, "id-book")

    assert s3.deleted == []
    assert set(m.entries) == {"Bundle/EPUB/Book.epub", "Bundle/PDF/Book.pdf"}
