"""Restore the versioned books bucket to a point in time.

Recovery rolls keys back by copying an old version forward as a new current
version, or by adding a delete marker. It never deletes an object version:
no VersionId is ever passed to delete_object, and delete_objects is not used.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

RESTORE_PREFIXES = ("books/", "models/", "manifest/")


@dataclass
class RestoreAction:
    key: str
    action: Literal["copy-forward", "delete-marker"]
    version_id: str | None


class RestoreError(Exception):
    def __init__(self, message: str, applied: int):
        super().__init__(message)
        self.applied = applied


def list_all_versions(s3, bucket: str, prefixes=RESTORE_PREFIXES) -> tuple[list[dict], list[dict]]:
    """Page list_object_versions for every prefix; return (versions, markers)."""
    versions: list[dict] = []
    markers: list[dict] = []
    for prefix in prefixes:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        while True:
            page = s3.list_object_versions(**kwargs)
            versions.extend(page.get("Versions", []))
            markers.extend(page.get("DeleteMarkers", []))
            if not page.get("IsTruncated"):
                break
            kwargs["KeyMarker"] = page["NextKeyMarker"]
            kwargs["VersionIdMarker"] = page.get("NextVersionIdMarker")
    return versions, markers


def plan_restore(versions: list[dict], markers: list[dict], at: datetime) -> list[RestoreAction]:
    by_key: dict[str, list[tuple[dict, bool]]] = {}
    for v in versions:
        by_key.setdefault(v["Key"], []).append((v, False))
    for m in markers:
        by_key.setdefault(m["Key"], []).append((m, True))

    actions = []
    for key in sorted(by_key):
        items = by_key[key]
        current = next(((i, is_m) for i, is_m in items if i.get("IsLatest")), None)
        if current is None:
            continue
        past = [(i, is_m) for i, is_m in items if i["LastModified"] <= at]
        target = max(past, key=lambda t: (t[0]["LastModified"], t[1])) if past else None  # tie: prefer the marker
        cur_item, cur_is_marker = current
        if target is None or target[1]:
            if not cur_is_marker:
                actions.append(RestoreAction(key, "delete-marker", None))
        else:
            t_item = target[0]
            if cur_is_marker:
                actions.append(RestoreAction(key, "copy-forward", t_item["VersionId"]))
            elif t_item["VersionId"] != cur_item["VersionId"]:
                etag, cur_etag = t_item.get("ETag"), cur_item.get("ETag")
                # Optimisation only, and it fails open: a missing or differing ETag falls back to copying.
                if not (etag and etag == cur_etag):  # a previous restore already put this content back
                    actions.append(RestoreAction(key, "copy-forward", t_item["VersionId"]))
    return actions


COPY_EXTRA_ARGS = {"StorageClass": "INTELLIGENT_TIERING", "ChecksumAlgorithm": "SHA256"}


def apply_restore(s3, bucket: str, actions, on_applied=None) -> int:
    """Apply in order; stop at the first error with RestoreError(applied=n)."""
    applied = 0
    for a in actions:
        try:
            if a.action == "copy-forward":
                s3.copy({"Bucket": bucket, "Key": a.key, "VersionId": a.version_id}, bucket, a.key,
                        ExtraArgs=dict(COPY_EXTRA_ARGS))  # metadata is kept by the default COPY directive
            else:
                s3.delete_object(Bucket=bucket, Key=a.key)  # no VersionId: adds a delete marker
        except Exception as exc:
            raise RestoreError(f"{a.action} {a.key} failed: {exc}", applied) from exc
        applied += 1
        if on_applied:
            on_applied(a)
    return applied
