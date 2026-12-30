from datetime import datetime, timedelta, timezone

import pytest
import yaml

from ebook_indexer.cli import main
from ebook_indexer.restore import RestoreAction, RestoreError, apply_restore, plan_restore

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
AT = T0 + timedelta(days=5)


def ver(key, vid, days, latest=False, etag=None):
    d = {"Key": key, "VersionId": vid, "IsLatest": latest, "LastModified": T0 + timedelta(days=days)}
    if etag:
        d["ETag"] = etag
    return d


def marker(key, vid, days, latest=False):
    return {"Key": key, "VersionId": vid, "IsLatest": latest, "LastModified": T0 + timedelta(days=days)}


def test_overwritten_key_copied_forward_to_version_at_t():
    versions = [ver("books/a.epub", "v1", 1), ver("books/a.epub", "v2", 3), ver("books/a.epub", "v3", 8, latest=True)]
    assert plan_restore(versions, [], AT) == [RestoreAction("books/a.epub", "copy-forward", "v2")]


def test_key_deleted_after_t_restored():
    versions = [ver("books/a.epub", "v1", 1)]
    markers = [marker("books/a.epub", "m1", 8, latest=True)]
    assert plan_restore(versions, markers, AT) == [RestoreAction("books/a.epub", "copy-forward", "v1")]


def test_key_created_after_t_gets_delete_marker():
    versions = [ver("books/new.epub", "v1", 8, latest=True)]
    assert plan_restore(versions, [], AT) == [RestoreAction("books/new.epub", "delete-marker", None)]


def test_unchanged_key_no_action():
    versions = [ver("books/a.epub", "v1", 1, latest=True)]
    assert plan_restore(versions, [], AT) == []


def test_target_marker_with_newer_version_gets_delete_marker():
    versions = [ver("books/a.epub", "v1", 1), ver("books/a.epub", "v2", 8, latest=True)]
    markers = [marker("books/a.epub", "m1", 3)]
    assert plan_restore(versions, markers, AT) == [RestoreAction("books/a.epub", "delete-marker", None)]


def test_tie_between_version_and_marker_prefers_marker():
    versions = [ver("books/a.epub", "v1", 3), ver("books/a.epub", "v2", 8, latest=True)]
    markers = [marker("books/a.epub", "m1", 3)]
    assert plan_restore(versions, markers, AT) == [RestoreAction("books/a.epub", "delete-marker", None)]


def test_deleted_now_and_absent_at_target_no_action():
    markers = [marker("books/a.epub", "m1", 8, latest=True)]
    versions = [ver("books/a.epub", "v1", 7)]
    assert plan_restore(versions, markers, AT) == []
    # target is a marker and current is a marker too
    versions = [ver("books/b.epub", "v1", 1)]
    markers = [marker("books/b.epub", "m1", 3), marker("books/b.epub", "m2", 8, latest=True)]
    assert plan_restore(versions, markers, AT) == []


def test_rerun_after_copy_forward_is_a_no_op_when_etag_matches():
    versions = [ver("books/a.epub", "v1", 1, etag='"x"'), ver("books/a.epub", "v2", 9, latest=True, etag='"x"')]
    assert plan_restore(versions, [], AT) == []


def test_actions_sorted_by_key():
    versions = [ver("manifest/library.json", "v1", 1), ver("manifest/library.json", "v2", 8, latest=True),
                ver("books/b", "v1", 1), ver("books/b", "v2", 8, latest=True)]
    assert [a.key for a in plan_restore(versions, [], AT)] == ["books/b", "manifest/library.json"]


class FakeS3:
    def __init__(self, fail_on=None):
        self.copies, self.copy_object_calls, self.deletes, self.copy_kwargs = [], [], [], []
        self.fail_on = fail_on

    def copy(self, CopySource, Bucket, Key, **kw):
        if Key == self.fail_on:
            raise RuntimeError("boom")
        self.copies.append((CopySource, Bucket, Key))
        self.copy_kwargs.append(kw)

    def copy_object(self, **kw):
        self.copy_object_calls.append(kw)

    def delete_object(self, **kw):
        self.deletes.append(kw)

    def delete_objects(self, **kw):
        raise AssertionError("delete_objects must not be used")


ACTIONS = [RestoreAction("books/a", "copy-forward", "v1"), RestoreAction("books/b", "delete-marker", None)]


def test_apply_uses_managed_copy_for_large_objects():
    s3 = FakeS3()
    assert apply_restore(s3, "bkt", ACTIONS) == 2
    assert s3.copies == [({"Bucket": "bkt", "Key": "books/a", "VersionId": "v1"}, "bkt", "books/a")]
    assert s3.copy_kwargs == [{"ExtraArgs": {"StorageClass": "INTELLIGENT_TIERING", "ChecksumAlgorithm": "SHA256"}}]
    assert s3.copy_object_calls == []


def test_apply_never_deletes_versions():
    s3 = FakeS3()
    apply_restore(s3, "bkt", ACTIONS)
    assert s3.deletes == [{"Bucket": "bkt", "Key": "books/b"}]
    assert all("VersionId" not in d for d in s3.deletes)


def test_apply_stops_on_first_error_and_reports_count():
    s3 = FakeS3(fail_on="books/a")
    with pytest.raises(RestoreError) as ei:
        apply_restore(s3, "bkt", ACTIONS)
    assert ei.value.applied == 0
    assert s3.deletes == []


class PagedS3(FakeS3):
    """list_object_versions over a fixed list, two items per page."""

    def __init__(self, versions, markers):
        super().__init__()
        self.items = sorted([(v, "v") for v in versions] + [(m, "m") for m in markers],
                            key=lambda t: (t[0]["Key"], t[0]["VersionId"]))
        self.list_calls = []

    def list_object_versions(self, Bucket, Prefix, KeyMarker=None, VersionIdMarker=None):
        self.list_calls.append((Prefix, KeyMarker, VersionIdMarker))
        items = [t for t in self.items if t[0]["Key"].startswith(Prefix)]
        start = 0
        if KeyMarker:
            start = next(i for i, t in enumerate(items)
                         if (t[0]["Key"], t[0]["VersionId"]) == (KeyMarker, VersionIdMarker)) + 1
        page = items[start:start + 2]
        out = {"Versions": [t[0] for t in page if t[1] == "v"],
               "DeleteMarkers": [t[0] for t in page if t[1] == "m"],
               "IsTruncated": start + 2 < len(items)}
        if out["IsTruncated"]:
            out["NextKeyMarker"] = page[-1][0]["Key"]
            out["NextVersionIdMarker"] = page[-1][0]["VersionId"]
        return out


def write_config(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"output_dir": "out", "metadata_dir": "metadata", "aws_region": "us-east-1",
                                   "books_bucket": "bkt", "site_bucket": "", "cloudfront_distribution_id": ""}))
    return str(cfg)


def patch_boto(monkeypatch, fake):
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake)


def test_cli_rejects_to_without_timezone(tmp_path, monkeypatch, capsys):
    fake = PagedS3([], [])
    patch_boto(monkeypatch, fake)
    assert main(["restore", "--config", write_config(tmp_path), "--to", "2026-12-06T12:00:00"]) == 2
    assert "timezone" in capsys.readouterr().err
    assert fake.list_calls == []


def test_cli_pages_list_object_versions_and_dry_runs(tmp_path, monkeypatch, capsys):
    versions = [ver(f"books/k{i}", "v1", 1) for i in range(3)] + [ver(f"books/k{i}", "v2", 8, latest=True) for i in range(3)]
    fake = PagedS3(versions, [])
    patch_boto(monkeypatch, fake)
    rc = main(["restore", "--config", write_config(tmp_path), "--to", "2026-12-06T12:00:00Z"])
    out = capsys.readouterr().out
    assert rc == 0
    assert sum(1 for c in fake.list_calls if c[0] == "books/" ) >= 3  # 6 items, 2 per page
    assert {c[0] for c in fake.list_calls} == {"books/", "models/", "manifest/"}
    assert out.count("copy-forward books/k") == 3 and "copy-forward books/k0 v1" in out
    assert fake.copies == []


def test_cli_apply_prints_publish_hint(tmp_path, monkeypatch, capsys):
    fake = PagedS3([ver("books/a", "v1", 1), ver("books/a", "v2", 8, latest=True)], [])
    patch_boto(monkeypatch, fake)
    assert main(["restore", "--config", write_config(tmp_path), "--to", "2026-12-06T12:00:00+00:00", "--apply"]) == 0
    out = capsys.readouterr().out
    assert len(fake.copies) == 1
    assert "Now run scripts/publish-new.sh to rebuild the site from the restored manifest." in out


def test_cli_warns_when_plan_hides_manifest_and_splits_counts(tmp_path, monkeypatch, capsys):
    fake = PagedS3([ver("manifest/library.json", "v1", 8, latest=True)], [])
    patch_boto(monkeypatch, fake)
    assert main(["restore", "--config", write_config(tmp_path), "--to", "2026-12-06T12:00:00Z"]) == 0
    cap = capsys.readouterr()
    assert "warning: this plan hides the manifest" in cap.err
    assert "0 copy-forward, 1 delete-marker" in cap.out


def test_cli_apply_prints_each_action(tmp_path, monkeypatch, capsys):
    fake = PagedS3([ver("books/a", "v1", 1), ver("books/a", "v2", 8, latest=True)], [])
    patch_boto(monkeypatch, fake)
    main(["restore", "--config", write_config(tmp_path), "--to", "2026-12-06T12:00:00Z", "--apply"])
    out = capsys.readouterr().out
    assert "copy-forward books/a v1" in out and "1 copy-forward, 0 delete-marker" in out


def test_model_keys_are_restored_like_books():
    versions = [ver("models/Coll/Goblin.zip", "v1", 1), ver("models/Coll/Goblin.zip", "v2", 8, latest=True),
                ver("models/Coll/New.zip", "v1", 8, latest=True)]
    assert plan_restore(versions, [], AT) == [
        RestoreAction("models/Coll/Goblin.zip", "copy-forward", "v1"),
        RestoreAction("models/Coll/New.zip", "delete-marker", None)]


def test_cli_restore_lists_models_prefix_and_plans_model_keys(tmp_path, monkeypatch, capsys):
    fake = PagedS3([ver("models/Coll/Goblin.zip", "v1", 1), ver("models/Coll/Goblin.zip", "v2", 8, latest=True)], [])
    patch_boto(monkeypatch, fake)
    assert main(["restore", "--config", write_config(tmp_path), "--to", "2026-12-06T12:00:00Z", "--apply"]) == 0
    assert "copy-forward models/Coll/Goblin.zip v1" in capsys.readouterr().out
    assert fake.copies == [({"Bucket": "bkt", "Key": "models/Coll/Goblin.zip", "VersionId": "v1"},
                            "bkt", "models/Coll/Goblin.zip")]
