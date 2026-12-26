"""A tiny in-memory S3 for CLI-level tests, plus a helper that seeds a manifest from files on disk."""
import io
from pathlib import Path

from botocore.exceptions import ClientError

from ebook_indexer.covers import thumbnail_webp
from ebook_indexer.pipeline import extract_file
from ebook_indexer.group import book_id, normalize_name
from ebook_indexer.ingest import _sha256_file as sha256_file
from ebook_indexer.manifest import (
    Manifest,
    ManifestEntry,
    cover_key,
    meta_to_dict,
    save_manifest,
)
from ebook_indexer.scan import scan_library


class _Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class FakeS3:
    def __init__(self):
        self.objects = {}  # (bucket, key) -> (bytes, etag)
        self.puts = []
        self.deleted = []
        self.meta = {}
        self._n = 0

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        self._store(Bucket, Key, Path(Filename).read_bytes())
        self.meta[(Bucket, Key)] = dict((ExtraArgs or {}).get("Metadata", {}))

    def head_object(self, Bucket, Key):
        data, etag = self.get_object(Bucket, Key)["Body"].read(), self.objects[(Bucket, Key)][1]
        return {"ContentLength": len(data), "ETag": etag, "Metadata": self.meta.get((Bucket, Key), {})}

    def _store(self, bucket, key, data):
        self._n += 1
        self.objects[(bucket, key)] = (data, f'"etag-{self._n}"')
        return self.objects[(bucket, key)][1]

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"},
                               "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
        data, etag = self.objects[(Bucket, Key)]
        return {"Body": _Body(data), "ETag": etag}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.puts.append(Key)
        return {"ETag": self._store(Bucket, Key, Body)}

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.objects.pop((Bucket, Key), None)


def seed_manifest(s3: FakeS3, bucket: str, library: Path) -> Manifest:
    """Put every book under `library` into the fake bucket's manifest (and its cover)."""
    manifest = Manifest()
    for f in scan_library(library):
        meta = extract_file(f)
        cover = thumbnail_webp(meta.cover) if meta.cover else None
        sha = sha256_file(f.path)
        meta.cover = cover
        if cover:
            s3.put_object(Bucket=bucket, Key=cover_key(sha), Body=cover)
        manifest.entries[f.rel_path] = ManifestEntry(
            id=book_id(f.bundle, normalize_name(Path(f.rel_path).name)), kind="book",
            bundle=f.bundle, rel_path=f.rel_path, format=f.format, size=f.size, sha256=sha,
            s3_key=f"books/{f.rel_path}", added_at="2026-01-01", updated_at=None,
            meta=meta_to_dict(meta))
    save_manifest(s3, bucket, manifest)
    return manifest
