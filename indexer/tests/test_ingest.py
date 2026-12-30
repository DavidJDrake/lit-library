import hashlib

import pytest
from botocore.exceptions import ClientError

from ebook_indexer import ingest
from ebook_indexer.ingest import ingest_inbox, upload_extra_args
from ebook_indexer.manifest import (
    MANIFEST_KEY,
    Manifest,
    ManifestConflict,
    ManifestEntry,
    load_manifest,
    save_manifest,
)
from ebook_indexer.models import ExtractedMeta

BUCKET = "bkt"
TODAY = "2026-12-26"


def _err(code, status, op):
    return ClientError({"Error": {"Code": code},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class _Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class FakeS3:
    def __init__(self):
        self.objects = {}  # (bucket, key) -> (bytes, etag)
        self.meta = {}     # (bucket, key) -> metadata dict
        self.uploads = []
        self.fail_upload_keys = set()
        self.corrupt_metadata = False
        self.fail_manifest_puts = 0
        self._n = 0

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        self.uploads.append({"Key": Key, "ExtraArgs": ExtraArgs})
        if Key in self.fail_upload_keys:
            raise RuntimeError("connection reset mid-upload")
        with open(Filename, "rb") as fh:
            data = fh.read()
        self._n += 1
        self.objects[(Bucket, Key)] = (data, f'"etag-{self._n}"')
        md = dict((ExtraArgs or {}).get("Metadata", {}))
        if self.corrupt_metadata:
            md["sha256"] = "0" * 64
        self.meta[(Bucket, Key)] = md

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise _err("404", 404, "HeadObject")
        data, etag = self.objects[(Bucket, Key)]
        return {"ContentLength": len(data), "ETag": etag,
                "Metadata": self.meta.get((Bucket, Key), {})}

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise _err("NoSuchKey", 404, "GetObject")
        body, etag = self.objects[(Bucket, Key)]
        return {"Body": _Body(body), "ETag": etag}

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kw):
        if Key == MANIFEST_KEY and self.fail_manifest_puts:
            self.fail_manifest_puts -= 1
            raise _err("InternalError", 500, "PutObject")
        current = self.objects.get((Bucket, Key))
        if IfNoneMatch == "*" and current is not None:
            raise _err("PreconditionFailed", 412, "PutObject")
        if IfMatch is not None and (current is None or current[1] != IfMatch):
            raise _err("PreconditionFailed", 412, "PutObject")
        self._n += 1
        etag = f'"etag-{self._n}"'
        self.objects[(Bucket, Key)] = (Body, etag)
        return {"ETag": etag}


@pytest.fixture(autouse=True)
def fake_extract(monkeypatch):
    def extract(f):
        return ExtractedMeta(title=f.path.stem.replace("_", " "), authors=["A"])
    monkeypatch.setattr(ingest, "extract_file", extract)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put(inbox, rel, data=b"data"):
    p = inbox / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def fresh():
    s3 = FakeS3()
    m = Manifest()
    save_manifest(s3, BUCKET, m)
    return s3, m


def test_upload_extra_args():
    assert upload_extra_args("ab") == {
        "StorageClass": "INTELLIGENT_TIERING", "ChecksumAlgorithm": "SHA256",
        "Metadata": {"sha256": "ab"}}


def test_new_file_uploaded_verified_recorded_then_deleted(tmp_path):
    s3, m = fresh()
    p = put(tmp_path, "Bundle/EPUB/Book One.epub", b"hello")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == ["Bundle/EPUB/Book One.epub"]
    assert report.failed == []
    key = "books/Bundle/EPUB/Book One.epub"
    assert s3.objects[(BUCKET, key)][0] == b"hello"
    assert s3.uploads[0]["ExtraArgs"] == upload_extra_args(sha(b"hello"))
    e = m.entries["Bundle/EPUB/Book One.epub"]
    assert (e.kind, e.bundle, e.format, e.size, e.sha256, e.s3_key) == (
        "book", "Bundle", "epub", 5, sha(b"hello"), key)
    assert e.added_at == TODAY and e.updated_at is None
    assert e.meta["title"] == "Book One" and e.meta["has_cover"] is False
    assert load_manifest(s3, BUCKET).entries.keys() == m.entries.keys()
    assert not p.exists()


def test_upload_failure_keeps_local_file_and_manifest_unchanged(tmp_path):
    s3, m = fresh()
    p = put(tmp_path, "B/EPUB/x.epub", b"abc")
    s3.fail_upload_keys.add("books/B/EPUB/x.epub")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == [] and report.failed[0][0] == "B/EPUB/x.epub"
    assert p.exists() and m.entries == {}
    assert load_manifest(s3, BUCKET).entries == {}
    s3.fail_upload_keys.clear()
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == ["B/EPUB/x.epub"] and not p.exists()
    assert len(load_manifest(s3, BUCKET).entries) == 1


def test_verify_mismatch_fails_and_keeps_file(tmp_path):
    s3, m = fresh()
    p = put(tmp_path, "B/x.epub", b"abc")
    s3.corrupt_metadata = True
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed and p.exists() and m.entries == {}


def test_same_content_is_duplicate_not_uploaded(tmp_path):
    s3, m = fresh()
    put(tmp_path, "B/a.epub", b"same")
    ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    n = len(s3.uploads)
    p = put(tmp_path, "B/copy.epub", b"same")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.duplicates == [("B/copy.epub", "B/a.epub")]
    assert len(s3.uploads) == n and not p.exists()
    assert list(m.entries) == ["B/a.epub"]


def test_duplicate_with_missing_s3_object_is_reuploaded_as_update(tmp_path):
    s3, m = fresh()
    put(tmp_path, "B/a.epub", b"same")
    ingest_inbox(tmp_path, s3, BUCKET, m, "2026-01-01")
    del s3.objects[(BUCKET, "books/B/a.epub")]  # delete-marked / hand deleted
    p = put(tmp_path, "B/copy.epub", b"same")
    n = len(s3.uploads)
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.updated == ["B/a.epub"] and report.duplicates == []
    assert [u["Key"] for u in s3.uploads[n:]] == ["books/B/a.epub"]
    assert s3.uploads[n]["ExtraArgs"] == upload_extra_args(sha(b"same"))
    assert s3.objects[(BUCKET, "books/B/a.epub")][0] == b"same"
    assert list(m.entries) == ["B/a.epub"]
    assert m.entries["B/a.epub"].added_at == "2026-01-01"
    assert m.entries["B/a.epub"].updated_at == TODAY
    assert not p.exists()


def test_duplicate_with_wrong_size_or_sha_is_reuploaded(tmp_path):
    s3, m = fresh()
    put(tmp_path, "B/a.epub", b"same")
    ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    s3.meta[(BUCKET, "books/B/a.epub")] = {"sha256": "0" * 64}
    p = put(tmp_path, "B/copy.epub", b"same")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.updated == ["B/a.epub"] and not p.exists()
    assert s3.meta[(BUCKET, "books/B/a.epub")]["sha256"] == sha(b"same")


def test_duplicate_reupload_failure_keeps_local_file(tmp_path):
    s3, m = fresh()
    put(tmp_path, "B/a.epub", b"same")
    ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    del s3.objects[(BUCKET, "books/B/a.epub")]
    s3.fail_upload_keys.add("books/B/a.epub")
    p = put(tmp_path, "B/copy.epub", b"same")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed and p.exists()


def test_same_path_new_content_is_update_keeping_added_at(tmp_path):
    s3, m = fresh()
    put(tmp_path, "B/a.epub", b"v1")
    ingest_inbox(tmp_path, s3, BUCKET, m, "2026-01-01")
    put(tmp_path, "B/a.epub", b"version two")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.updated == ["B/a.epub"] and report.added == []
    e = m.entries["B/a.epub"]
    assert e.added_at == "2026-01-01" and e.updated_at == TODAY
    assert e.sha256 == sha(b"version two") and e.size == 11


def test_vendor_rename_flagged_not_replaced(tmp_path, monkeypatch):
    s3, m = fresh()
    put(tmp_path, "B/EPUB/Great Book.epub", b"old")
    ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    put(tmp_path, "B/EPUB/Great_Book_2nd.epub", b"new")
    # same extracted title, different file name
    monkeypatch.setattr(ingest, "extract_file", lambda f: ExtractedMeta(title="Great Book"))
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == ["B/EPUB/Great_Book_2nd.epub"]
    assert report.likely_replacements == [
        ("B/EPUB/Great_Book_2nd.epub", "B/EPUB/Great Book.epub")]
    assert set(m.entries) == {"B/EPUB/Great Book.epub", "B/EPUB/Great_Book_2nd.epub"}


def test_manifest_conflict_aborts_and_keeps_file(tmp_path):
    s3, m = fresh()
    other = load_manifest(s3, BUCKET)
    save_manifest(s3, BUCKET, other)  # someone else wrote; m.etag is now stale
    p1 = put(tmp_path, "B/a.epub", b"1")
    p2 = put(tmp_path, "B/b.epub", b"2")
    with pytest.raises(ManifestConflict):
        ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert p1.exists() and p2.exists()
    assert load_manifest(s3, BUCKET).entries == {}
    assert m.entries == {}


def test_unicode_names_round_trip(tmp_path):
    s3, m = fresh()
    rel = "Café – Vol. 2/EPUB/Café – Vol. 2 (2nd ed.).epub"
    put(tmp_path, rel, b"u")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == [rel]
    assert (BUCKET, "books/" + rel) in s3.objects
    loaded = load_manifest(s3, BUCKET)
    assert loaded.entries[rel].s3_key == "books/" + rel
    assert loaded.entries[rel].bundle == "Café – Vol. 2"


def test_empty_dirs_removed_after_ingest(tmp_path):
    s3, m = fresh()
    put(tmp_path, "B/EPUB/a.epub", b"1")
    (tmp_path / "Empty/Deeper").mkdir(parents=True)
    put(tmp_path, "Keep/notes.txt", b"x")
    ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert not (tmp_path / "B").exists()
    assert not (tmp_path / "Empty").exists()
    assert (tmp_path / "Keep/notes.txt").exists() and tmp_path.exists()


def test_cover_thumbnail_stored(tmp_path, monkeypatch):
    s3, m = fresh()
    put(tmp_path, "B/a.epub", b"1")
    monkeypatch.setattr(ingest, "extract_file",
                        lambda f: ExtractedMeta(title="a", cover=b"raw"))
    monkeypatch.setattr(ingest, "thumbnail_webp", lambda b: b"WEBP")
    ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert s3.objects[(BUCKET, f"manifest/covers/{sha(b'1')}.webp")][0] == b"WEBP"
    assert m.entries["B/a.epub"].meta["has_cover"] is True


def test_generic_save_failure_rolls_back_and_continues(tmp_path):
    s3, m = fresh()
    p1 = put(tmp_path, "B/a.epub", b"1")
    p2 = put(tmp_path, "B/b.epub", b"2")
    s3.fail_manifest_puts = 1
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert [r for r, _ in report.failed] == ["B/a.epub"]
    assert p1.exists() and not p2.exists()
    assert list(m.entries) == ["B/b.epub"]
    assert list(load_manifest(s3, BUCKET).entries) == ["B/b.epub"]
    assert report.added == ["B/b.epub"]


def test_symlinked_files_are_skipped_and_targets_survive(tmp_path):
    s3, m = fresh()
    lib = tmp_path / "lib"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    t_new = put(lib, "n.epub", b"new")
    t_dup = put(lib, "d.epub", b"dup")
    put(inbox, "B/real.epub", b"dup")
    ingest_inbox(inbox, s3, BUCKET, m, TODAY)  # records sha of b"dup"
    (inbox / "B").mkdir(exist_ok=True)
    (inbox / "B/link_new.epub").symlink_to(t_new)
    (inbox / "B/link_dup.epub").symlink_to(t_dup)
    n = len(s3.uploads)
    report = ingest_inbox(inbox, s3, BUCKET, m, TODAY)
    assert sorted(report.failed) == [
        ("B/link_dup.epub", "symlink: not ingested"),
        ("B/link_new.epub", "symlink: not ingested")]
    assert t_new.read_bytes() == b"new" and t_dup.read_bytes() == b"dup"
    assert len(s3.uploads) == n and report.duplicates == []
    assert list(m.entries) == ["B/real.epub"]


def _model_entry(rel="models/Coll/Goblin.zip", sha256="m" * 64, id="mid", bundle="Coll"):
    return ManifestEntry(id=id, kind="model", bundle=bundle, rel_path=rel, format="zip", size=4,
                         sha256=sha256, s3_key=rel, added_at="2026-01-01", updated_at=None,
                         meta={"title": "Goblin", "has_cover": False})


def test_sha_match_with_a_model_whose_s3_copy_is_missing_is_a_new_book(tmp_path):
    s3, m = fresh()
    model = _model_entry(sha256=sha(b"same"))  # no S3 object: "not current"
    m.entries[model.rel_path] = model
    put(tmp_path, "B/pack.zip", b"same")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [] and report.added == ["B/pack.zip"] and report.updated == []
    assert m.entries[model.rel_path] is model and model.kind == "model"
    assert m.entries["B/pack.zip"].kind == "book"
    assert [u["Key"] for u in s3.uploads] == ["books/B/pack.zip"]


def test_book_rel_path_colliding_with_a_model_is_refused(tmp_path):
    s3, m = fresh()
    model = _model_entry()
    m.entries[model.rel_path] = model
    p = put(tmp_path, "models/Coll/Goblin.zip", b"other")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [("models/Coll/Goblin.zip",
                              "ValueError: models/Coll/Goblin.zip collides with a non-book manifest entry")]
    assert s3.uploads == [] and p.exists() and m.entries[model.rel_path] is model


def test_book_id_colliding_with_a_model_is_refused(tmp_path):
    from ebook_indexer.group import book_id
    s3, m = fresh()
    model = _model_entry(id=book_id("B", "goblin"), bundle="B", rel="models/B/Goblin.zip")
    m.entries[model.rel_path] = model
    p = put(tmp_path, "B/Goblin.epub", b"book bytes")
    report = ingest_inbox(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [("B/Goblin.epub", "ValueError: id collides with models/B/Goblin.zip")]
    assert s3.uploads == [] and p.exists()
