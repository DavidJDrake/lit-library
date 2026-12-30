import yaml

from ebook_indexer.group import book_id, normalize_name
from ebook_indexer.manifest import Manifest, ManifestEntry
from ebook_indexer.model_catalog import build_models

COLL = "Lovecraftian Horrors STL Miniatures by NSMiniatures"


def _entry(set_name="deep_one_hybrid", coll=COLL, has_cover=True, sha="a" * 64):
    rel = f"models/{coll}/{set_name}.zip"
    return ManifestEntry(
        id=book_id(coll, normalize_name(set_name)), kind="model", bundle=coll, rel_path=rel,
        format="zip", size=123, sha256=sha, s3_key=rel, added_at="2026-02-03", updated_at=None,
        meta={"title": "Deep One Hybrid", "has_cover": has_cover, "part_count": 4,
              "file_types": [".stl"]})


def _manifest(*entries):
    return Manifest(entries={e.rel_path: e for e in entries})


def _ov(tmp_path, data):
    p = tmp_path / "models-overrides.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def test_model_entry_becomes_model_item(tmp_path):
    e = _entry()
    loaded = []
    books, covers = build_models(_manifest(e), tmp_path / "none.yaml", {},
                                 lambda sha: loaded.append(sha) or b"webp")
    (b,) = books
    assert (b.kind, b.id, b.title, b.bundle, b.category) == ("model", e.id, "Deep One Hybrid", COLL, "")
    assert b.authors == [] and b.added_at == "2026-02-03"
    assert [(f.type, f.size, f.s3_key, f.rel_path) for f in b.formats] == [
        ("zip", 123, e.s3_key, e.rel_path)]
    assert b.formats[0].s3_key.startswith("models/")
    assert b.model == {"source": None, "scale": None, "supported": None, "type": None,
                       "partCount": 4, "fileTypes": [".stl"]}
    assert b.edition_id == b.work_id == ""  # catalog falls back to id
    assert covers == {e.id: b"webp"} and loaded == ["a" * 64]


def test_cover_not_loaded_without_has_cover(tmp_path):
    e = _entry(has_cover=False)
    books, covers = build_models(_manifest(e), tmp_path / "x.yaml", {},
                                 lambda sha: (_ for _ in ()).throw(AssertionError("loaded")))
    assert covers == {}


def test_books_in_manifest_ignored(tmp_path):
    e = _entry()
    b = ManifestEntry(id="bk", kind="book", bundle="B", rel_path="B/x.epub", format="epub", size=1,
                      sha256="b" * 64, s3_key="B/x.epub", added_at="2024-01-01", updated_at=None, meta={})
    books, _ = build_models(_manifest(e, b), tmp_path / "x.yaml", {}, lambda s: None)
    assert [x.id for x in books] == [e.id]


def test_collection_override_then_item_override(tmp_path):
    e = _entry()
    ov = _ov(tmp_path, {
        COLL: {"creator": "NSMiniatures", "source": "Humble", "type": "Miniatures", "scale": "32 mm"},
        e.id: {"title": "Deep One (Pre-supported)", "supported": True, "creator": ["A", "B"],
               "scale": "28 mm"},
    })
    (b,), _ = build_models(_manifest(e), ov, {}, lambda s: None)
    assert b.title == "Deep One (Pre-supported)"
    assert b.authors == ["A", "B"]
    assert b.model == {"source": "Humble", "scale": "28 mm", "supported": True, "type": "Miniatures",
                       "partCount": 4, "fileTypes": [".stl"]}


def test_creator_string_becomes_list(tmp_path):
    e = _entry()
    (b,), _ = build_models(_manifest(e), _ov(tmp_path, {COLL: {"creator": "NSM"}}), {}, lambda s: None)
    assert b.authors == ["NSM"]


def test_unknown_type_ignored(tmp_path, capsys):
    e = _entry()
    (b,), _ = build_models(_manifest(e), _ov(tmp_path, {e.id: {"type": "Spaceships"}}), {},
                           lambda s: None)
    assert b.model["type"] is None
    assert "Spaceships" in capsys.readouterr().err


def test_added_written_for_models(tmp_path):
    e = _entry()
    added = {"other": "2020-01-01"}
    build_models(_manifest(e), tmp_path / "x.yaml", added, lambda s: None)
    assert added == {"other": "2020-01-01", e.id: "2026-02-03"}


def test_override_values_are_type_checked(tmp_path, capsys):
    e = _entry()
    ov = _ov(tmp_path, {e.id: {"title": 1984, "source": 2.5, "scale": 28, "creator": 5,
                               "supported": "no", "type": ["Terrain"]}})
    (b,), _ = build_models(_manifest(e), ov, {}, lambda s: None)
    assert b.title == "1984"
    assert b.model["source"] == "2.5" and b.model["scale"] == "28"
    assert b.authors == [] and b.model["supported"] is None and b.model["type"] is None
    err = capsys.readouterr().err
    for name in ("creator", "supported", "type"):
        assert f"ignoring {name}" in err


def test_creator_list_must_be_all_strings(tmp_path, capsys):
    e = _entry()
    ov = _ov(tmp_path, {COLL: {"creator": ["A", 3]}, e.id: {"supported": False, "title": True}})
    (b,), _ = build_models(_manifest(e), ov, {}, lambda s: None)
    assert b.authors == [] and b.model["supported"] is False and b.title == "Deep One Hybrid"
    err = capsys.readouterr().err
    assert "ignoring creator" in err and "ignoring title" in err


def test_missing_file_types_become_an_empty_list(tmp_path):
    e = _entry()
    e.meta.pop("file_types")
    (b,), _ = build_models(_manifest(e), tmp_path / "x.yaml", {}, lambda s: None)
    assert b.model["fileTypes"] == []
    e.meta["file_types"] = None
    (b,), _ = build_models(_manifest(e), tmp_path / "x.yaml", {}, lambda s: None)
    assert b.model["fileTypes"] == []
