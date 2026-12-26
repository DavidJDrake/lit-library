import pytest
from botocore.exceptions import ClientError

from ebook_indexer.manifest import (
    MANIFEST_KEY,
    Manifest,
    ManifestConflict,
    ManifestEntry,
    ManifestMissing,
    cover_key,
    load_manifest,
    meta_from_dict,
    meta_to_dict,
    save_manifest,
)
from ebook_indexer.models import ExtractedMeta


def _err(code: str, status: int, op: str) -> ClientError:
    return ClientError({"Error": {"Code": code},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class _Body:
    def __init__(self, data: bytes):
        self._data = data

    def read(self) -> bytes:
        return self._data


class FakeS3:
    def __init__(self):
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.puts: list[dict] = []
        self._n = 0

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise _err("NoSuchKey", 404, "GetObject")
        body, etag = self.objects[(Bucket, Key)]
        return {"Body": _Body(body), "ETag": etag}

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kw):
        self.puts.append({"Bucket": Bucket, "Key": Key, "IfMatch": IfMatch,
                          "IfNoneMatch": IfNoneMatch, **kw})
        current = self.objects.get((Bucket, Key))
        if IfNoneMatch == "*" and current is not None:
            raise _err("PreconditionFailed", 412, "PutObject")
        if IfMatch is not None and (current is None or current[1] != IfMatch):
            raise _err("PreconditionFailed", 412, "PutObject")
        self._n += 1
        etag = f'"etag-{self._n}"'
        self.objects[(Bucket, Key)] = (Body, etag)
        return {"ETag": etag}


def entry(rel_path: str, sha: str = "a" * 64) -> ManifestEntry:
    return ManifestEntry(
        id="id-" + sha[:4], kind="book", bundle=rel_path.split("/", 1)[0],
        rel_path=rel_path, format="epub", size=123, sha256=sha,
        s3_key="books/" + rel_path, added_at="2026-01-01T00:00:00Z",
        updated_at=None,
        meta={"title": "Café", "authors": ["Zoë"], "has_cover": True},
    )


def test_round_trip_preserves_entries_and_unicode_paths():
    s3 = FakeS3()
    rel = "Café – Vol. 2/EPUB/Café – Vol. 2 (2nd ed.).epub"
    e = entry(rel)
    m = Manifest(entries={rel: e}, etag=None)
    etag = save_manifest(s3, "bkt", m)
    assert m.etag == etag
    assert s3.puts[0]["Key"] == MANIFEST_KEY
    assert s3.puts[0]["ContentType"] == "application/json"
    assert "Café – Vol. 2".encode() in s3.objects[("bkt", MANIFEST_KEY)][0]
    loaded = load_manifest(s3, "bkt")
    assert loaded.etag == etag
    assert loaded.entries == {rel: e}
    assert loaded.by_sha256() == {e.sha256: e}
    assert loaded.ids() == {e.id}


def test_first_save_requires_absent_object():
    s3 = FakeS3()
    save_manifest(s3, "bkt", Manifest(entries={}, etag=None))
    assert s3.puts[0]["IfNoneMatch"] == "*"
    with pytest.raises(ManifestConflict):
        save_manifest(s3, "bkt", Manifest(entries={}, etag=None))


def test_stale_etag_conflicts():
    s3 = FakeS3()
    save_manifest(s3, "bkt", Manifest(entries={}, etag=None))
    a = load_manifest(s3, "bkt")
    b = load_manifest(s3, "bkt")
    a.entries["x/y.epub"] = entry("x/y.epub")
    save_manifest(s3, "bkt", a)
    assert s3.puts[-1]["IfMatch"] == b.etag
    b.entries["z/w.epub"] = entry("z/w.epub", "b" * 64)
    with pytest.raises(ManifestConflict):
        save_manifest(s3, "bkt", b)
    assert set(load_manifest(s3, "bkt").entries) == {"x/y.epub"}


def test_conflict_codes_409_and_concurrent_request():
    class S3409(FakeS3):
        def put_object(self, **kw):
            raise _err("ConditionalRequestConflict", 409, "PutObject")

    with pytest.raises(ManifestConflict):
        save_manifest(S3409(), "bkt", Manifest(entries={}, etag='"e"'))


def test_other_errors_propagate():
    class S3Denied(FakeS3):
        def put_object(self, **kw):
            raise _err("AccessDenied", 403, "PutObject")

    with pytest.raises(ClientError):
        save_manifest(S3Denied(), "bkt", Manifest(entries={}, etag=None))


def test_load_missing_raises():
    with pytest.raises(ManifestMissing):
        load_manifest(FakeS3(), "bkt")


def test_cover_key():
    assert cover_key("abc") == "manifest/covers/abc.webp"


def test_meta_round_trip_drops_cover():
    m = ExtractedMeta(title="T", authors=["A", "B"], description="d", subjects=["s"],
                      isbn="123", publisher="P", year=2020, cover=b"\x89PNG",
                      archive_kind="comic")
    d = meta_to_dict(m)
    assert d["has_cover"] is True
    assert "cover" not in d
    back = meta_from_dict(d)
    assert back == ExtractedMeta(**{**m.__dict__, "cover": None})
    assert meta_to_dict(ExtractedMeta())["has_cover"] is False
