import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from ebook_indexer.cli import main
from ebook_indexer.hashes import HashCache
from ebook_indexer.manifest import ManifestConflict, MANIFEST_KEY, load_manifest, cover_key
from ebook_indexer.migrate import EmptyScan, diff_catalogs, expected_etag, migrate
from s3fakes import FakeS3
from test_cli import BUCKET, write_config

MiB = 1024 * 1024


def _lib(tmp_path, make_epub):
    root = tmp_path / "lib"
    make_epub(dest=root / "Hacking by No Starch Press" / "EPUB" / "one.epub")
    make_epub(dest=root / "Fiction" / "EPUB" / "two.epub", title="Two", authors=("A. Writer",))
    return root


def _run(root, s3, tmp_path, apply):
    return migrate(root, s3, BUCKET, HashCache(tmp_path / "hashes.json"), "2026-12-26", apply)


def test_expected_etag_single_part(tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"hello world")
    assert expected_etag(f) == hashlib.md5(b"hello world").hexdigest()


def test_expected_etag_multipart_matches_known_value(tmp_path):
    f = tmp_path / "big.bin"
    f.write_bytes(b"\0" * (20 * MiB))
    parts = [b"\0" * (8 * MiB), b"\0" * (8 * MiB), b"\0" * (4 * MiB)]
    want = hashlib.md5(b"".join(hashlib.md5(p).digest() for p in parts)).hexdigest() + "-3"
    assert expected_etag(f) == want


def test_dry_run_uploads_nothing(tmp_path, make_epub):
    root, s3 = _lib(tmp_path, make_epub), FakeS3()
    report = _run(root, s3, tmp_path, apply=False)
    assert len(report.uploaded) == 2 and report.matched == 0
    assert not s3.objects and not s3.puts and not s3.uploads


def test_missing_and_mismatched_files_uploaded_when_apply(tmp_path, make_epub):
    root, s3 = _lib(tmp_path, make_epub), FakeS3()
    s3.page_size = 1  # exercise paging
    good = root / "Hacking by No Starch Press" / "EPUB" / "one.epub"
    s3.upload_file(str(good), BUCKET, "books/Hacking by No Starch Press/EPUB/one.epub")
    s3.objects[(BUCKET, "books/Fiction/EPUB/two.epub")] = (b"junk", '"deadbeef"')
    s3.uploads.clear()
    report = _run(root, s3, tmp_path, apply=True)
    assert report.matched == 1
    assert report.uploaded == []
    assert report.mismatched_reuploaded == ["Fiction/EPUB/two.epub"]
    assert s3.uploads == ["books/Fiction/EPUB/two.epub"]
    m = load_manifest(s3, BUCKET)
    assert set(m.entries) == {"Hacking by No Starch Press/EPUB/one.epub", "Fiction/EPUB/two.epub"}
    e = m.entries["Fiction/EPUB/two.epub"]
    assert e.kind == "book" and e.s3_key == "books/Fiction/EPUB/two.epub" and e.added_at == "2026-12-26"
    assert (BUCKET, cover_key(e.sha256)) in s3.objects
    assert s3.meta[(BUCKET, "books/Fiction/EPUB/two.epub")]["sha256"] == e.sha256


def test_missing_file_is_listed_as_uploaded(tmp_path, make_epub):
    root, s3 = _lib(tmp_path, make_epub), FakeS3()
    report = _run(root, s3, tmp_path, apply=True)
    assert sorted(report.uploaded) == ["Fiction/EPUB/two.epub", "Hacking by No Starch Press/EPUB/one.epub"]


def test_extra_s3_keys_reported_not_deleted(tmp_path, make_epub):
    root, s3 = _lib(tmp_path, make_epub), FakeS3()
    s3.objects[(BUCKET, "books/Old/stray.epub")] = (b"x", '"1"')
    report = _run(root, s3, tmp_path, apply=True)
    assert report.extra_in_s3 == ["books/Old/stray.epub"]
    assert (BUCKET, "books/Old/stray.epub") in s3.objects and not s3.deleted


def test_refuses_existing_manifest(tmp_path, make_epub):
    root, s3 = _lib(tmp_path, make_epub), FakeS3()
    s3.put_object(Bucket=BUCKET, Key=MANIFEST_KEY, Body=b'{"version":1,"entries":[]}')
    with pytest.raises(ManifestConflict):
        _run(root, s3, tmp_path, apply=True)
    assert json.loads(s3.objects[(BUCKET, MANIFEST_KEY)][0]) == {"version": 1, "entries": []}


def test_diff_catalogs_empty_for_identical_builds_and_reports_title_change():
    a = {"generatedAt": "1", "books": [{"id": "x", "title": "T", "coverUrl": "/covers/x.webp"}]}
    b = {"generatedAt": "2", "books": [{"id": "x", "title": "T", "coverUrl": "/other/x.webp"}]}
    assert diff_catalogs(a, b) == []
    b["books"][0]["title"] = "U"
    out = diff_catalogs(a, b)
    assert len(out) == 1 and "title" in out[0] and "x" in out[0]
    b["books"][0]["coverUrl"] = None
    assert any("coverUrl" in d for d in diff_catalogs(a, b))
    assert any("only in" in d for d in diff_catalogs(a, {"books": []}))


@pytest.fixture
def fake(monkeypatch):
    s3 = FakeS3()
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: s3)
    return s3


def test_cli_migrate_then_verify_matches_and_detects_drift(tmp_path, make_epub, fake, capsys):
    root = _lib(tmp_path, make_epub)
    cfg = write_config(tmp_path, root)
    assert main(["migrate", "--config", str(cfg)]) == 0
    assert not fake.objects  # dry run
    assert main(["migrate", "--config", str(cfg), "--apply"]) == 0
    assert main(["verify-migration", "--config", str(cfg)]) == 0
    assert not (tmp_path / "metadata" / "added.json").exists()  # verify wrote nothing
    # change a title in the manifest: verify must fail and say so
    m = load_manifest(fake, BUCKET)
    next(iter(m.entries.values())).meta["title"] = "Changed"
    from ebook_indexer.manifest import save_manifest
    save_manifest(fake, BUCKET, m)
    capsys.readouterr()
    assert main(["verify-migration", "--config", str(cfg)]) == 1
    assert "title" in capsys.readouterr().out


def test_cli_migrate_requires_library_root(tmp_path, fake):
    assert main(["migrate", "--config", str(write_config(tmp_path))]) == 2


def test_expected_etag_boundaries(tmp_path):
    f = tmp_path / "b.bin"
    f.write_bytes(b"")
    assert expected_etag(f) == hashlib.md5(b"").hexdigest()
    f.write_bytes(b"\1" * (8 * MiB - 1))
    assert expected_etag(f) == hashlib.md5(b"\1" * (8 * MiB - 1)).hexdigest()
    f.write_bytes(b"\1" * (8 * MiB))
    assert expected_etag(f) == hashlib.md5(hashlib.md5(b"\1" * (8 * MiB)).digest()).hexdigest() + "-1"


def _big_lib(tmp_path):
    root = tmp_path / "biglib"
    big = root / "Fiction" / "PDF" / "big.zip"
    big.parent.mkdir(parents=True)
    big.write_bytes(b"\0" * (9 * MiB))
    return root, big, "books/Fiction/PDF/big.zip"


def test_migrate_multipart_etag_matches(tmp_path):
    root, big, key = _big_lib(tmp_path)
    s3 = FakeS3()
    s3.objects[(BUCKET, key)] = (big.read_bytes(), f'"{expected_etag(big)}"')
    report = _run(root, s3, tmp_path, apply=True)
    assert report.matched == 1 and not report.uploaded and not report.mismatched_reuploaded
    assert not s3.uploads


def test_migrate_multipart_etag_mismatch_reuploaded(tmp_path):
    root, big, key = _big_lib(tmp_path)
    s3 = FakeS3()
    s3.objects[(BUCKET, key)] = (big.read_bytes(), '"abc-2"')
    report = _run(root, s3, tmp_path, apply=True)
    assert report.matched == 0 and report.mismatched_reuploaded == ["Fiction/PDF/big.zip"]
    assert s3.uploads == [key]


def test_progress_and_existing_manifest_note_on_stderr(tmp_path, make_epub, fake, capsys):
    root = _lib(tmp_path, make_epub)
    cfg = write_config(tmp_path, root)
    fake.put_object(Bucket=BUCKET, Key=MANIFEST_KEY, Body=b'{"version":1,"entries":[]}')
    assert main(["migrate", "--config", str(cfg)]) == 0
    err = capsys.readouterr().err
    assert "a manifest already exists; --apply will refuse" in err


def test_progress_line_every_100_files(tmp_path, capsys):
    root = tmp_path / "many"
    (root / "Fiction" / "PDF").mkdir(parents=True)
    for i in range(100):
        (root / "Fiction" / "PDF" / f"f{i:03}.zip").write_bytes(b"%d" % i)
    report = _run(root, FakeS3(), tmp_path, apply=False)
    out = capsys.readouterr()
    assert "parity: 100/100 files" in out.err
    assert "parity:" not in out.out
    assert len(report.uploaded) == 100


def test_migrate_refuses_empty_scan(tmp_path):
    root, s3 = tmp_path / "empty", FakeS3()
    root.mkdir()
    for apply in (False, True):
        with pytest.raises(EmptyScan):
            _run(root, s3, tmp_path, apply=apply)
    assert not s3.objects


def test_cli_migrate_empty_scan_exits_2(tmp_path, fake, capsys):
    root = tmp_path / "empty"
    root.mkdir()
    cfg = write_config(tmp_path, root)
    assert main(["migrate", "--config", str(cfg), "--apply"]) == 2
    assert "no books" in capsys.readouterr().err
    assert not fake.objects


def test_dry_run_with_existing_manifest_still_checks_full_parity(tmp_path, make_epub):
    root, s3 = _lib(tmp_path, make_epub), FakeS3()
    _run(root, s3, tmp_path, apply=True)
    report = _run(root, s3, tmp_path, apply=False)
    assert (report.matched, report.uploaded, report.mismatched_reuploaded) == (2, [], [])
    del s3.objects[(BUCKET, "books/Fiction/EPUB/two.epub")]
    report = _run(root, s3, tmp_path, apply=False)
    assert (report.matched, report.uploaded) == (1, ["Fiction/EPUB/two.epub"])


def test_verify_migration_ignores_model_entries(tmp_path, make_epub, fake):
    from ebook_indexer.manifest import ManifestEntry, save_manifest
    root = _lib(tmp_path, make_epub)
    cfg = write_config(tmp_path, root)
    assert main(["migrate", "--config", str(cfg), "--apply"]) == 0
    m = load_manifest(fake, BUCKET)
    m.entries["models/Coll/Goblin.zip"] = ManifestEntry(
        id="m1", kind="model", bundle="Coll", rel_path="models/Coll/Goblin.zip", format="zip",
        size=5, sha256="e" * 64, s3_key="models/Coll/Goblin.zip", added_at="2026-12-29",
        updated_at=None, meta={"title": "Goblin"})
    save_manifest(fake, BUCKET, m)
    assert main(["verify-migration", "--config", str(cfg)]) == 0
    # the books/ parity listing never sees model keys, so they are not "extra in S3"
    fake.objects[(BUCKET, "models/Coll/Goblin.zip")] = (b"zip", '"e"')
    report = _run(root, fake, tmp_path, apply=False)
    assert report.extra_in_s3 == []
