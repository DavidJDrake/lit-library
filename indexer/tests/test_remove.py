import json

import pytest
from botocore.exceptions import ClientError

from ebook_indexer.manifest import Manifest, ManifestConflict, ManifestEntry, MANIFEST_KEY
from ebook_indexer.remove import remove_items


class FakeS3:
    def __init__(self, bucket: str = "bkt", fail_delete_on: str | None = None):
        self.bucket = bucket
        self.fail_delete_on = fail_delete_on  # S3 key whose delete raises
        self.deleted: list[dict] = []
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {
            (bucket, MANIFEST_KEY): (b"{}", '"etag-0"'),
        }
        self._n = 0

    def delete_object(self, Bucket, Key, **kw):
        assert "VersionId" not in kw, "remove must never pass VersionId"
        if Key == self.fail_delete_on:
            raise ClientError({"Error": {"Code": "InternalError"},
                               "ResponseMetadata": {"HTTPStatusCode": 500}},
                              "DeleteObject")
        self.deleted.append({"Bucket": Bucket, "Key": Key, **kw})
        self.objects.pop((Bucket, Key), None)
        return {}

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kw):
        current = self.objects.get((Bucket, Key))
        if IfMatch is not None and (current is None or current[1] != IfMatch):
            raise ClientError({"Error": {"Code": "PreconditionFailed"},
                               "ResponseMetadata": {"HTTPStatusCode": 412}},
                              "PutObject")
        self._n += 1
        etag = f'"etag-{self._n}"'
        self.objects[(Bucket, Key)] = (Body, etag)
        return {"ETag": etag}

    def stored_manifest_rel_paths(self) -> list[str]:
        body, _ = self.objects[(self.bucket, MANIFEST_KEY)]
        return [e["rel_path"] for e in json.loads(body)["entries"]]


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


def test_delete_failure_mid_loop_keeps_manifest_in_step_with_s3():
    # Formats are deleted in rel_path order: EPUB first, then PDF (which fails).
    s3 = FakeS3(fail_delete_on="books/Bundle/PDF/Book.pdf")
    epub = entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64)
    pdf = entry("Bundle/PDF/Book.pdf", "id-book", "pdf", "b" * 64)
    other = entry("Bundle/EPUB/Other.epub", "id-other", "epub", "c" * 64)
    m = manifest_with(epub, pdf, other)

    with pytest.raises(ClientError):
        remove_items(s3, "bkt", m, "id-book")

    # The EPUB was delete-marked, so its entry is dropped and the manifest saved.
    assert [d["Key"] for d in s3.deleted] == ["books/Bundle/EPUB/Book.epub"]
    assert set(m.entries) == {"Bundle/PDF/Book.pdf", "Bundle/EPUB/Other.epub"}
    assert sorted(s3.stored_manifest_rel_paths()) == [
        "Bundle/EPUB/Other.epub", "Bundle/PDF/Book.pdf"]


def test_manifest_conflict_after_deletes_propagates_with_removed():
    s3 = FakeS3()
    epub = entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64)
    pdf = entry("Bundle/PDF/Book.pdf", "id-book", "pdf", "b" * 64)
    m = manifest_with(epub, pdf)
    m.etag = '"stale"'  # someone else wrote the manifest since it was read

    with pytest.raises(ManifestConflict) as info:
        remove_items(s3, "bkt", m, "id-book")

    assert info.value.removed == ["Bundle/EPUB/Book.epub", "Bundle/PDF/Book.pdf"]
    assert sorted(d["Key"] for d in s3.deleted) == [
        "books/Bundle/EPUB/Book.epub", "books/Bundle/PDF/Book.pdf"]
    # the stored manifest was not overwritten
    assert s3.objects[("bkt", MANIFEST_KEY)] == (b"{}", '"etag-0"')


def model_entry(rel_path: str, model_id: str, sha: str) -> ManifestEntry:
    return ManifestEntry(
        id=model_id, kind="model", bundle=rel_path.split("/")[1], rel_path=rel_path,
        format="zip", size=10, sha256=sha, s3_key=rel_path,
        added_at="2026-12-29", updated_at=None, meta={"title": "Goblin"},
    )


def test_remove_model_entry_by_id_and_rel_path():
    for target in ("id-model", "models/Coll/Goblin.zip"):
        s3 = FakeS3()
        model = model_entry("models/Coll/Goblin.zip", "id-model", "d" * 64)
        book = entry("Bundle/EPUB/Book.epub", "id-book", "epub", "a" * 64)
        m = manifest_with(model, book)

        removed = remove_items(s3, "bkt", m, target)

        assert removed == ["models/Coll/Goblin.zip"]
        assert s3.deleted == [{"Bucket": "bkt", "Key": "models/Coll/Goblin.zip"}]
        assert set(m.entries) == {"Bundle/EPUB/Book.epub"}
        assert s3.stored_manifest_rel_paths() == ["Bundle/EPUB/Book.epub"]
