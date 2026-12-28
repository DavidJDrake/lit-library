"""The library manifest: the catalogue of every stored book, kept as one S3 object.

Writes are conditional on the ETag that was read, so two runs (or a run racing a
restore) cannot silently overwrite each other's entries.
"""
import json
from dataclasses import dataclass, field, fields

from botocore.exceptions import ClientError

from ebook_indexer.models import ExtractedMeta

MANIFEST_KEY = "manifest/library.json"
MANIFEST_VERSION = 1

_CONFLICT_CODES = {"PreconditionFailed", "ConditionalRequestConflict"}
_CONFLICT_STATUSES = {409, 412}


def cover_key(sha256: str) -> str:
    return f"manifest/covers/{sha256}.webp"


class ManifestConflict(Exception):
    """The manifest changed (or already exists) since it was read."""


class ManifestMissing(Exception):
    """No manifest object exists in the bucket."""


@dataclass
class ManifestEntry:
    id: str
    kind: str  # "book" now; "model" reserved
    bundle: str
    rel_path: str
    format: str
    size: int
    sha256: str
    s3_key: str
    added_at: str
    updated_at: str | None
    meta: dict


@dataclass
class Manifest:
    entries: dict[str, ManifestEntry] = field(default_factory=dict)  # keyed by rel_path
    etag: str | None = None

    def by_sha256(self) -> dict[str, ManifestEntry]:
        return {e.sha256: e for e in self.entries.values()}

    def ids(self) -> set[str]:
        return {e.id for e in self.entries.values()}


def meta_to_dict(meta: ExtractedMeta) -> dict:
    d = {f.name: getattr(meta, f.name) for f in fields(ExtractedMeta) if f.name != "cover"}
    d["has_cover"] = meta.cover is not None
    return d


def meta_from_dict(d: dict) -> ExtractedMeta:
    names = {f.name for f in fields(ExtractedMeta)} - {"cover"}
    return ExtractedMeta(**{k: v for k, v in d.items() if k in names}, cover=None)


def _error_info(exc: ClientError) -> tuple[str, int | None]:
    code = exc.response.get("Error", {}).get("Code", "")
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code, status


def load_manifest(s3, bucket: str) -> Manifest:
    try:
        resp = s3.get_object(Bucket=bucket, Key=MANIFEST_KEY)
    except ClientError as exc:
        code, _ = _error_info(exc)
        if code in ("NoSuchKey", "404"):
            raise ManifestMissing(f"s3://{bucket}/{MANIFEST_KEY} does not exist") from exc
        raise
    data = json.loads(resp["Body"].read().decode("utf-8"))
    entries = {}
    for raw in data["entries"]:
        e = ManifestEntry(**raw)
        entries[e.rel_path] = e
    return Manifest(entries=entries, etag=resp["ETag"])


def save_manifest(s3, bucket: str, manifest: Manifest) -> str:
    body = json.dumps(
        {"version": MANIFEST_VERSION,
         "entries": [vars(manifest.entries[k]) for k in sorted(manifest.entries)]},
        ensure_ascii=False,
    ).encode("utf-8")
    cond = {"IfMatch": manifest.etag} if manifest.etag is not None else {"IfNoneMatch": "*"}
    try:
        resp = s3.put_object(Bucket=bucket, Key=MANIFEST_KEY, Body=body,
                             ContentType="application/json", **cond)
    except ClientError as exc:
        code, status = _error_info(exc)
        if code in _CONFLICT_CODES or status in _CONFLICT_STATUSES:
            raise ManifestConflict(
                f"manifest changed since it was read ({code or status})") from exc
        raise
    manifest.etag = resp["ETag"]
    return manifest.etag
