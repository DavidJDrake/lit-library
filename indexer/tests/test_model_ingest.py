import hashlib
from pathlib import Path
import io
import zipfile

import pytest
from PIL import Image

from ebook_indexer import model_ingest
from ebook_indexer.group import book_id, normalize_name
from ebook_indexer.ingest import upload_extra_args
from ebook_indexer.manifest import (
    Manifest,
    ManifestEntry,
    cover_key,
    load_manifest,
    save_manifest,
)
from ebook_indexer.model_ingest import ingest_models, model_rel_path
from test_ingest import FakeS3  # same in-memory S3 as the books ingest tests

BUCKET = "bkt"
TODAY = "2026-12-29"


def fresh():
    s3 = FakeS3()
    m = Manifest()
    save_manifest(s3, BUCKET, m)
    return s3, m


def make_zip(path, members=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    members = members or {"body.stl": b"solid x\nendsolid x\n"}
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def make_png(path, color=(200, 30, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    path.write_bytes(buf.getvalue())
    return path


def make_folder(root):
    (root / "sub").mkdir(parents=True)
    (root / "a.stl").write_bytes(b"solid a\nendsolid a\n")
    (root / "sub" / "b.3mf").write_bytes(b"3mf-bytes")
    return root


@pytest.fixture(autouse=True)
def no_preview(monkeypatch):
    monkeypatch.setattr(model_ingest, "pick_preview", lambda *a, **k: None)


def test_model_rel_path():
    assert model_rel_path("Coll", "Goblin") == "models/Coll/Goblin.zip"


def test_zip_set_uploaded_recorded_and_deleted(tmp_path):
    s3, m = fresh()
    z = make_zip(tmp_path / "Coll" / "Goblin_King.zip",
                 {"a.stl": b"x", "b.3mf": b"y", "c.stl": b"z", "readme.txt": b"r"})
    data = z.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [] and report.added == ["Coll/Goblin_King.zip"]
    key = "models/Coll/Goblin_King.zip"
    assert s3.objects[(BUCKET, key)][0] == data
    assert s3.meta[(BUCKET, key)]["sha256"] == sha
    assert s3.uploads[0]["ExtraArgs"] == upload_extra_args(sha)
    e = m.entries[key]
    assert (e.kind, e.bundle, e.format, e.s3_key, e.size, e.sha256) == (
        "model", "Coll", "zip", key, len(data), sha)
    assert e.id == book_id("Coll", normalize_name("Goblin_King"))
    assert e.added_at == TODAY and e.updated_at is None
    assert e.meta == {"title": "Goblin King", "has_cover": False,
                      "part_count": 3, "file_types": [".3mf", ".stl"]}
    assert load_manifest(s3, BUCKET).entries.keys() == m.entries.keys()
    assert not z.exists()


def test_folder_set_zipped_deterministically(tmp_path):
    shas = []
    for n in ("one", "two"):
        inbox = tmp_path / n
        make_folder(inbox / "Coll" / "Dragon")
        (inbox / "Coll" / "Dragon" / ".DS_Store").write_bytes(b"junk")
        s3, m = fresh()
        report = ingest_models(inbox, s3, BUCKET, m, TODAY)
        assert report.failed == [] and report.added == ["Coll/Dragon"]
        shas.append(m.entries["models/Coll/Dragon.zip"].sha256)
        assert not (inbox / ".staging").exists()
        assert not (inbox / "Coll" / "Dragon").exists()
        body = s3.objects[(BUCKET, "models/Coll/Dragon.zip")][0]
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            assert zf.namelist() == ["a.stl", "sub/b.3mf"]
            assert all(i.compress_type == zipfile.ZIP_DEFLATED for i in zf.infolist())
        e = m.entries["models/Coll/Dragon.zip"]
        assert e.meta["part_count"] == 2 and e.meta["file_types"] == [".3mf", ".stl"]
    assert shas[0] == shas[1]


def test_folder_set_skips_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.stl").write_bytes(b"secret")
    folder = make_folder(tmp_path / "inbox" / "Coll" / "Dragon")
    (folder / "link.stl").symlink_to(outside / "secret.stl")
    (folder / "linkdir").symlink_to(outside, target_is_directory=True)
    s3, m = fresh()
    report = ingest_models(tmp_path / "inbox", s3, BUCKET, m, TODAY)
    assert report.failed == []
    with zipfile.ZipFile(io.BytesIO(s3.objects[(BUCKET, "models/Coll/Dragon.zip")][0])) as zf:
        assert zf.namelist() == ["a.stl", "sub/b.3mf"]
    assert (outside / "secret.stl").read_bytes() == b"secret"  # nothing followed or deleted
    assert not folder.exists()


def test_preview_uploaded_to_cover_key(tmp_path, monkeypatch):
    monkeypatch.setattr(model_ingest, "pick_preview", lambda *a, **k: b"WEBP")
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    e = m.entries["models/Coll/Goblin.zip"]
    assert s3.objects[(BUCKET, cover_key(e.sha256))][0] == b"WEBP"
    assert e.meta["has_cover"] is True


def test_preview_failure_does_not_block(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bad mesh")
    monkeypatch.setattr(model_ingest, "pick_preview", boom)
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == ["Coll/Goblin.zip"] and report.failed == []
    assert m.entries["models/Coll/Goblin.zip"].meta["has_cover"] is False


def test_upload_failure_keeps_local_files(tmp_path):
    s3, m = fresh()
    s3.fail_upload_keys.add("models/Coll/Goblin.zip")
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    s3.fail_upload_keys.add("models/Coll/Dragon.zip")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert len(report.failed) == 2 and report.added == []
    assert z.exists() and folder.exists() and m.entries == {}
    assert not (tmp_path / ".staging").exists()


def test_manifest_save_failure_keeps_local_files_and_rolls_back(tmp_path):
    s3, m = fresh()
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    s3.fail_manifest_puts = 1
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert len(report.failed) == 1 and report.added == []
    assert z.exists() and m.entries == {}


def test_same_name_new_content_is_update(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip", {"a.stl": b"v1"})
    ingest_models(tmp_path, s3, BUCKET, m, "2026-01-01")
    first = m.entries["models/Coll/Goblin.zip"]
    make_zip(tmp_path / "Coll" / "Goblin.zip", {"a.stl": b"v2-longer"})
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.updated == ["models/Coll/Goblin.zip"] and report.added == []
    e = m.entries["models/Coll/Goblin.zip"]
    assert (e.id, e.added_at, e.updated_at) == (first.id, "2026-01-01", TODAY)
    assert e.sha256 != first.sha256
    assert len(m.entries) == 1


def test_identical_content_is_duplicate(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    again = make_zip(tmp_path / "Coll" / "Goblin.zip")
    n = len(s3.uploads)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.duplicates == [("Coll/Goblin.zip", "models/Coll/Goblin.zip")]
    assert len(s3.uploads) == n and not again.exists()


def test_duplicate_with_missing_s3_copy_is_reuploaded(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    del s3.objects[(BUCKET, "models/Coll/Goblin.zip")]
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.duplicates == [] and (BUCKET, "models/Coll/Goblin.zip") in s3.objects
    assert not z.exists()


def test_sidecar_alone_updates_preview(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    img = make_png(tmp_path / "Coll" / "Goblin.png")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    e = m.entries["models/Coll/Goblin.zip"]
    assert report.previews_updated == ["models/Coll/Goblin.zip"] and report.failed == []
    assert (BUCKET, cover_key(e.sha256)) in s3.objects
    assert e.meta["has_cover"] is True and e.meta["title"] == "Goblin"
    assert load_manifest(s3, BUCKET).entries["models/Coll/Goblin.zip"].meta["has_cover"] is True
    assert not img.exists()


def test_sidecar_beside_new_set_is_consumed(tmp_path, monkeypatch):
    monkeypatch.setattr(model_ingest, "pick_preview", lambda z, n, side: b"WEBP" if side else None)
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    img = make_png(tmp_path / "Coll" / "Goblin.png")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == ["Coll/Goblin.zip"] and report.failed == []
    assert m.entries["models/Coll/Goblin.zip"].meta["has_cover"] is True
    assert not img.exists()


def test_loose_file_reported_not_a_set(tmp_path):
    s3, m = fresh()
    (tmp_path / "stray.txt").write_text("x")
    (tmp_path / "Coll").mkdir()
    (tmp_path / "Coll" / "notes.txt").write_text("x")
    make_png(tmp_path / "Coll" / "Orphan.png")  # image with no set and no entry
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == []
    assert sorted(report.warnings) == [("Coll/Orphan.png", "not a set"),
                                       ("Coll/notes.txt", "not a set"),
                                       ("stray.txt", "not a set")]
    assert (tmp_path / "stray.txt").exists() and (tmp_path / "Coll" / "notes.txt").exists()


def test_book_entries_untouched(tmp_path):
    s3, m = fresh()
    book = ManifestEntry(id="b1", kind="book", bundle="B", rel_path="B/EPUB/x.epub", format="epub",
                         size=1, sha256="f" * 64, s3_key="books/B/EPUB/x.epub",
                         added_at="2026-01-01", updated_at=None, meta={"title": "X"})
    m.entries[book.rel_path] = book
    save_manifest(s3, BUCKET, m)
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert m.entries[book.rel_path] is book and book.updated_at is None
    assert len(m.entries) == 2


def test_sidecar_wins_over_zip_image_and_is_deleted(tmp_path, monkeypatch):
    from ebook_indexer.model_preview import pick_preview as real_pick
    monkeypatch.setattr(model_ingest, "pick_preview", real_pick)
    import os as _os
    inbox = tmp_path
    big = io.BytesIO()
    Image.frombytes("RGB", (200, 200), _os.urandom(200 * 200 * 3)).save(big, format="PNG")
    make_zip(inbox / "Coll" / "Goblin.zip", {"a.stl": b"x", "Goblin_render.png": big.getvalue()})
    img = make_png(inbox / "Coll" / "Goblin.png", (10, 200, 10))
    s3, m = fresh()
    report = ingest_models(inbox, s3, BUCKET, m, TODAY)
    assert report.failed == []
    e = m.entries["models/Coll/Goblin.zip"]
    cover = s3.objects[(BUCKET, cover_key(e.sha256))][0]
    side_img = Image.open(io.BytesIO(cover)).convert("RGB")
    r, g, b = side_img.getpixel((side_img.width // 2, side_img.height // 2))
    assert g > 150 and r < 80  # the green sidecar, not the noise image
    assert not img.exists()


def test_unreadable_sidecar_kept_and_reported_set_still_ingested(tmp_path):
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    bad = tmp_path / "Coll" / "Goblin.png"
    bad.write_bytes(b"not an image")
    s3, m = fresh()
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.added == ["Coll/Goblin.zip"]
    assert report.failed == [("Coll/Goblin.png", "sidecar image unreadable")]
    assert bad.exists() and "models/Coll/Goblin.zip" in m.entries


def test_sidecar_kept_when_not_the_source(tmp_path, monkeypatch):
    monkeypatch.setattr(model_ingest, "pick_preview", lambda *a, **k: None)
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    img = make_png(tmp_path / "Coll" / "Goblin.png")
    s3, m = fresh()
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert img.exists()


def test_rmtree_failure_leaves_no_set_shaped_folder(tmp_path, monkeypatch):
    make_folder(tmp_path / "Coll" / "Dragon")
    s3, m = fresh()

    def boom(path, *a, **k):
        raise OSError("disk says no")
    monkeypatch.setattr(model_ingest.shutil, "rmtree", boom)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert "models/Coll/Dragon.zip" in m.entries
    assert len(report.failed) == 1
    assert not (tmp_path / "Coll" / "Dragon").exists()
    monkeypatch.undo()
    again = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert again.added == [] and again.updated == [] and again.failed == []


def test_file_added_after_zip_is_preserved(tmp_path, monkeypatch):
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    s3, m = fresh()
    real = model_ingest._build_zip

    def build_then_add(f, dest):
        stats = real(f, dest)
        (f / "late.stl").write_bytes(b"late arrival")
        return stats
    monkeypatch.setattr(model_ingest, "_build_zip", build_then_add)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert (folder / "late.stl").read_bytes() == b"late arrival"
    assert (folder / "a.stl").exists()
    assert report.failed == [("Coll/Dragon", "ValueError: folder changed during ingest; left in place")]
    assert "models/Coll/Dragon.zip" in m.entries


def test_sha_match_with_book_entry_is_ignored(tmp_path):
    s3, m = fresh()
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    sha = hashlib.sha256(z.read_bytes()).hexdigest()
    book = ManifestEntry(id="b1", kind="book", bundle="B", rel_path="B/x.zip", format="zip",
                         size=1, sha256=sha, s3_key="books/B/x.zip",
                         added_at="2026-01-01", updated_at=None, meta={"title": "X"})
    m.entries[book.rel_path] = book
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert m.entries["B/x.zip"] is book and book.kind == "book"
    assert m.entries["models/Coll/Goblin.zip"].kind == "model"
    assert (BUCKET, "models/Coll/Goblin.zip") in s3.objects


def test_heal_keeps_existing_id_and_title(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, "2026-01-01")
    old = m.entries["models/Coll/Goblin.zip"]
    del s3.objects[(BUCKET, old.s3_key)]
    make_zip(tmp_path / "Coll" / "Other_Name.zip")  # identical bytes, different name
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    e = m.entries["models/Coll/Goblin.zip"]
    assert (e.id, e.added_at, e.meta["title"]) == (old.id, "2026-01-01", "Goblin")
    assert "models/Coll/Other_Name.zip" not in m.entries


def test_original_path_retaken_moves_files_to_recovered(tmp_path, monkeypatch):
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    s3, m = fresh()
    real_build = model_ingest._build_zip
    real_rename = model_ingest.os.rename

    def build_then_add(f, dest):
        stats = real_build(f, dest)
        (f / "late.stl").write_bytes(b"late arrival")
        return stats

    def rename_then_retake(src, dst):
        real_rename(src, dst)
        if Path(src) == folder:
            folder.mkdir()
            (folder / "new.stl").write_bytes(b"new writer")
    monkeypatch.setattr(model_ingest, "_build_zip", build_then_add)
    monkeypatch.setattr(model_ingest.os, "rename", rename_then_retake)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    recovered = tmp_path / "Coll" / "Dragon.recovered"
    assert (recovered / "late.stl").read_bytes() == b"late arrival"
    assert (folder / "new.stl").exists()
    assert len(report.failed) == 1 and str(recovered) in report.failed[0][1]
    assert not list((tmp_path / ".staging").rglob("*.stl"))


def test_stat_failure_counts_as_changed_and_restores(tmp_path, monkeypatch):
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    s3, m = fresh()
    real_walk = model_ingest.os.walk

    def walk_then_vanish(top, **kw):
        listing = list(real_walk(top, **kw))
        if str(top).endswith(".deleting"):
            (Path(top) / "a.stl").unlink()
        return iter(listing)
    monkeypatch.setattr(model_ingest.os, "walk", walk_then_vanish)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    # os.walk is also used while zipping; the vanished file only matters for the delete walk
    assert len(report.failed) == 1 and "left in place" in report.failed[0][1]
    assert (folder / "sub" / "b.3mf").exists()
    assert not list((tmp_path / ".staging").rglob("*.3mf"))


def test_non_model_collision_uploads_nothing(tmp_path):
    s3, m = fresh()
    book = ManifestEntry(id="b1", kind="book", bundle="models", rel_path="models/Coll/Goblin.zip",
                         format="zip", size=1, sha256="f" * 64, s3_key="books/x",
                         added_at="2026-01-01", updated_at=None, meta={})
    m.entries[book.rel_path] = book
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    puts_before = len(s3.objects)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert len(report.failed) == 1 and "collides" in report.failed[0][1]
    assert s3.uploads == [] and len(s3.objects) == puts_before and z.exists()
    assert m.entries[book.rel_path] is book


# --- final-review fixes ---------------------------------------------------------------------

@pytest.mark.parametrize("a, b", [("Lair Vol. 1", "Lair Vol. 2"), ("Orc 1.1", "Orc 1.2"),
                                  ("2026.11 Frostfall", "2026.12 Frostfall")])
def test_dotted_set_names_get_distinct_ids(tmp_path, a, b):
    s3, m = fresh()
    make_folder(tmp_path / "Coll" / a)
    make_zip(tmp_path / "Coll" / f"{b}.zip")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == []
    ea, eb = m.entries[model_rel_path("Coll", a)], m.entries[model_rel_path("Coll", b)]
    assert ea.id != eb.id
    assert ea.id == book_id("Coll", normalize_name(f"{a}.zip"))


def test_undotted_set_id_is_unchanged(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin_King.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert m.entries["models/Coll/Goblin_King.zip"].id == book_id("Coll", "goblinking")


@pytest.mark.parametrize("kind", ["model", "book"])
def test_id_collision_fails_the_set_and_uploads_nothing(tmp_path, kind):
    s3, m = fresh()
    other = ManifestEntry(id=book_id("Coll", "goblin"), kind=kind, bundle="Coll",
                          rel_path="models/Coll/goblin!.zip" if kind == "model" else "Coll/Goblin.epub",
                          format="zip" if kind == "model" else "epub", size=1, sha256="e" * 64,
                          s3_key="x", added_at="2026-01-01", updated_at=None, meta={})
    m.entries[other.rel_path] = other
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [("Coll/Goblin.zip", f"ValueError: id collides with {other.rel_path}")]
    assert s3.uploads == [] and z.exists() and "models/Coll/Goblin.zip" not in m.entries


@pytest.mark.parametrize("name", ["Dragon.recovered", "Dragon.recovered2"])
def test_recovered_folder_is_skipped_with_a_warning(tmp_path, name):
    s3, m = fresh()
    make_folder(tmp_path / "Coll" / name)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [] and report.added == []
    assert report.warnings == [(f"Coll/{name}", "needs review (recovered files)")]
    assert (tmp_path / "Coll" / name / "a.stl").exists() and s3.uploads == []


def test_not_a_set_is_a_warning_and_junk_is_silent(tmp_path):
    s3, m = fresh()
    (tmp_path / "stray.txt").write_text("x")
    (tmp_path / "desktop.ini").write_text("x")
    (tmp_path / "Coll").mkdir()
    (tmp_path / "Coll" / "desktop.ini").write_text("x")
    (tmp_path / "Coll" / "Goblin.zip:Zone.Identifier").write_text("x")
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [] and report.added == ["Coll/Goblin.zip"]
    assert report.warnings == [("stray.txt", "not a set")]


def test_folder_set_zip_skips_desktop_ini_and_zone_identifier(tmp_path):
    s3, m = fresh()
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    (folder / "desktop.ini").write_text("x")
    (folder / "a.stl:Zone.Identifier").write_text("x")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == []
    data = s3.objects[(BUCKET, "models/Coll/Dragon.zip")][0]
    assert zipfile.ZipFile(io.BytesIO(data)).namelist() == ["a.stl", "sub/b.3mf"]
    assert not folder.exists()


@pytest.mark.skipif(hasattr(__import__("os"), "geteuid") and __import__("os").geteuid() == 0,
                    reason="root can read a chmod 000 directory")
def test_unreadable_subdirectory_fails_before_upload(tmp_path):
    import os
    s3, m = fresh()
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    locked = folder / "locked"
    locked.mkdir()
    (locked / "c.stl").write_bytes(b"hidden")
    os.chmod(locked, 0)
    try:
        report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    finally:
        os.chmod(locked, 0o755)
    assert len(report.failed) == 1 and report.failed[0][0] == "Coll/Dragon"
    assert "Permission" in report.failed[0][1]
    assert s3.uploads == [] and "models/Coll/Dragon.zip" not in m.entries
    assert (locked / "c.stl").exists() and (folder / "a.stl").exists()


def test_unreadable_subdirectory_at_delete_time_puts_folder_back(tmp_path, monkeypatch):
    folder = make_folder(tmp_path / "Coll" / "Dragon")
    s3, m = fresh()
    real_walk = model_ingest.os.walk

    def walk(top, **kw):
        if str(top).endswith(".deleting"):
            assert kw.get("onerror") is not None
            kw["onerror"](PermissionError(13, "Permission denied", str(Path(top) / "sub")))
        return real_walk(top, **kw)
    monkeypatch.setattr(model_ingest.os, "walk", walk)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert len(report.failed) == 1 and "left in place" in report.failed[0][1]
    assert (folder / "sub" / "b.3mf").exists()


def test_zip_changed_during_ingest_is_kept(tmp_path, monkeypatch):
    s3, m = fresh()
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    real_verify = model_ingest._verify

    def verify_then_touch(*a, **k):
        real_verify(*a, **k)
        z.write_bytes(z.read_bytes() + b"more")  # a copy still being written
    monkeypatch.setattr(model_ingest, "_verify", verify_then_touch)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [("Coll/Goblin.zip",
                              "ValueError: file changed during ingest; left in place")]
    assert z.exists()


def test_duplicate_zip_changed_during_ingest_is_kept(tmp_path, monkeypatch):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    z = make_zip(tmp_path / "Coll" / "Goblin.zip")
    real_current = model_ingest._s3_copy_is_current

    def current_then_touch(*a, **k):
        out = real_current(*a, **k)
        z.write_bytes(z.read_bytes() + b"more")
        return out
    monkeypatch.setattr(model_ingest, "_s3_copy_is_current", current_then_touch)
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [("Coll/Goblin.zip",
                              "ValueError: file changed during ingest; left in place")]
    assert z.exists()


def test_second_sidecar_is_warned_and_left(tmp_path, monkeypatch):
    monkeypatch.setattr(model_ingest, "pick_preview", lambda z, n, side: b"WEBP" if side else None)
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    jpg = make_png(tmp_path / "Coll" / "Goblin.jpg")
    png = make_png(tmp_path / "Coll" / "Goblin.png")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.failed == [] and report.added == ["Coll/Goblin.zip"]
    assert report.warnings == [("Coll/Goblin.png", "unused sidecar (another image was used)")]
    assert not jpg.exists() and png.exists()


def test_second_loose_sidecar_is_warned_and_left(tmp_path):
    s3, m = fresh()
    make_zip(tmp_path / "Coll" / "Goblin.zip")
    ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    jpg = make_png(tmp_path / "Coll" / "Goblin.jpg")
    png = make_png(tmp_path / "Coll" / "Goblin.png")
    report = ingest_models(tmp_path, s3, BUCKET, m, TODAY)
    assert report.previews_updated == ["models/Coll/Goblin.zip"]
    assert report.warnings == [("Coll/Goblin.png", "unused sidecar (another image was used)")]
    assert not jpg.exists() and png.exists()
