"""Remove books from the library by id or by rel_path.

Deletes only the current S3 object (never a specific version, never a version
id), then drops the matching entries and saves the manifest once. Every matched
key is checked against the allowed prefixes before anything is deleted, so a bad
entry leaves the bucket and the manifest untouched.
"""
from ebook_indexer.manifest import Manifest, save_manifest

ALLOWED_PREFIXES = ("books/", "models/")


def remove_items(s3, bucket: str, manifest: Manifest, target: str) -> list[str]:
    if target in manifest.entries:
        matched = [manifest.entries[target]]
    else:
        matched = [e for e in manifest.entries.values() if e.id == target]
    if not matched:
        raise KeyError(f"nothing in the library matches {target!r}")

    for entry in matched:
        if not entry.s3_key.startswith(ALLOWED_PREFIXES):
            raise ValueError(
                f"refusing to delete {entry.s3_key!r}: outside books/ and models/")

    removed = []
    for entry in sorted(matched, key=lambda e: e.rel_path):
        s3.delete_object(Bucket=bucket, Key=entry.s3_key)
        removed.append(entry.rel_path)

    for rel_path in removed:
        del manifest.entries[rel_path]
    save_manifest(s3, bucket, manifest)
    return removed
