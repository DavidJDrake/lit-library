import json
from pathlib import Path

import yaml

import pytest

from ebook_indexer.cli import main
from ebook_indexer.config import load_config
from s3fakes import FakeS3, seed_manifest

BUCKET = "books-bkt"


def write_config(tmp_path, root=None, books_bucket=BUCKET, site_bucket="") -> Path:
    raw = {
        "output_dir": "out",
        "metadata_dir": "metadata",
        "aws_region": "us-east-1",
        "books_bucket": books_bucket,
        "site_bucket": site_bucket,
        "cloudfront_distribution_id": "",
    }
    if root is not None:
        raw["library_root"] = str(root)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump(raw))
    return cfg


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake)
    return fake


@pytest.fixture
def seeded(tmp_path, s3, make_epub):
    """A manifest in the fake bucket built from one epub; no library_root in the config."""
    src = tmp_path / "src"
    make_epub(dest=src / "Hacking by No Starch Press" / "EPUB" / "attacking_network_protocols.epub")
    seed_manifest(s3, BUCKET, src)
    return write_config(tmp_path)


def test_load_config_resolves_relative_dirs(tmp_path):
    cfg = write_config(tmp_path, tmp_path / "lib")
    c = load_config(cfg)
    assert c.output_dir == tmp_path / "out"
    assert c.metadata_dir == tmp_path / "metadata"


def test_index_builds_from_manifest_without_library_root(tmp_path, seeded, capsys):
    rc = main(["index", "--config", str(seeded), "--skip-enrich"])
    assert rc == 0
    data = json.loads((tmp_path / "out" / "catalog.json").read_text())
    assert len(data["books"]) == 1
    assert list((tmp_path / "out" / "covers").glob("*.webp"))
    assert "Indexed 1 books (1 with covers)" in capsys.readouterr().out


def test_index_refuses_missing_manifest_and_writes_nothing(tmp_path, s3, capsys):
    cfg = write_config(tmp_path)
    rc = main(["index", "--config", str(cfg), "--skip-enrich"])
    assert rc == 2
    assert f"refusing to index: manifest missing or empty in {BUCKET}" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "metadata" / "added.json").exists()


def test_index_refuses_empty_manifest(tmp_path, s3, capsys):
    from ebook_indexer.manifest import Manifest, save_manifest
    save_manifest(s3, BUCKET, Manifest())
    cfg = write_config(tmp_path)
    rc = main(["index", "--config", str(cfg), "--skip-enrich"])
    assert rc == 2
    assert "refusing to index: manifest missing or empty" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_prune_command_gone(tmp_path, capsys):
    cfg = write_config(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["prune", "--config", str(cfg)])
    assert exc.value.code == 2


def test_load_config_library_and_inbox_are_optional(tmp_path):
    c = load_config(write_config(tmp_path))
    assert c.library_root is None
    assert c.inbox_root is None
    cfg = tmp_path / "c2.yaml"
    cfg.write_text("library_root: /lib\ninbox_root: /inbox\noutput_dir: out\nmetadata_dir: metadata\n")
    c2 = load_config(cfg)
    assert c2.library_root == Path("/lib")
    assert c2.inbox_root == Path("/inbox")


def test_index_seeds_overrides_stub_when_missing(tmp_path, seeded):
    rc = main(["index", "--config", str(seeded), "--skip-enrich"])
    assert rc == 0
    overrides_path = tmp_path / "metadata" / "overrides.yaml"
    assert "Manual metadata overrides" in overrides_path.read_text()


def test_index_does_not_overwrite_existing_overrides(tmp_path, seeded):
    overrides_path = tmp_path / "metadata" / "overrides.yaml"
    overrides_path.parent.mkdir(parents=True)
    overrides_path.write_text("abc123:\n  category: Fiction\n")
    rc = main(["index", "--config", str(seeded), "--skip-enrich"])
    assert rc == 0
    assert overrides_path.read_text() == "abc123:\n  category: Fiction\n"


def test_ingest_prints_report_and_exits_1_on_failure(tmp_path, s3, make_epub, capsys):
    inbox = tmp_path / "inbox"
    make_epub(dest=inbox / "New Bundle" / "EPUB" / "good.epub")
    outside = make_epub(dest=tmp_path / "elsewhere" / "linked.epub", title="Elsewhere")
    (inbox / "New Bundle" / "EPUB" / "broken.epub").symlink_to(outside)  # ingest refuses symlinks
    from ebook_indexer.manifest import Manifest, save_manifest
    save_manifest(s3, BUCKET, Manifest())
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"inbox_root": str(inbox), "output_dir": "out",
                                   "metadata_dir": "metadata", "books_bucket": BUCKET}))
    rc = main(["ingest", "--config", str(cfg)])
    captured = capsys.readouterr()
    out = captured.out
    assert "added: 1" in out
    assert "likely replacement" not in out
    assert rc == 1
    assert "broken.epub" in captured.err
    assert (BUCKET, "books/New Bundle/EPUB/good.epub") in s3.objects


def test_ingest_requires_inbox_root(tmp_path, seeded, capsys):
    assert main(["ingest", "--config", str(seeded)]) == 2
    assert "inbox_root" in capsys.readouterr().err


def test_ingest_refuses_missing_inbox_root_path(tmp_path, s3, capsys):
    from ebook_indexer.manifest import Manifest, save_manifest
    save_manifest(s3, BUCKET, Manifest())
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"inbox_root": str(tmp_path / "nope"), "output_dir": "out",
                                   "metadata_dir": "metadata", "books_bucket": BUCKET}))
    assert main(["ingest", "--config", str(cfg)]) == 2
    err = capsys.readouterr().err
    assert "inbox_root" in err and "nope" in err


def test_remove_deletes_and_reports(tmp_path, seeded, s3, capsys):
    rel = "Hacking by No Starch Press/EPUB/attacking_network_protocols.epub"
    assert main(["remove", rel, "--config", str(seeded)]) == 0
    assert f"books/{rel}" in s3.deleted
    assert main(["remove", rel, "--config", str(seeded)]) == 2


def test_grouping_report_reads_the_manifest(tmp_path, seeded):
    assert main(["grouping-report", "--config", str(seeded)]) == 0
    report = (tmp_path / "out" / "grouping-report.md").read_text()
    assert "- Works (cards): 1" in report
    assert not (tmp_path / "out" / "catalog.json").exists()
    assert not (tmp_path / "metadata" / "added.json").exists()


def test_publish_requires_buckets(tmp_path, capsys):
    cfg = write_config(tmp_path, books_bucket="")
    rc = main(["publish", "--config", str(cfg)])
    assert rc == 2
    assert "books_bucket and site_bucket" in capsys.readouterr().err


def test_retry_failed_enrichment_clears_only_failed_cache_entries(tmp_path, s3, make_epub, capsys):
    # This test must stay offline. The book's own enrichment cache entry is
    # pre-seeded as a hit (keyed by its ISBN, as Enricher._cached_lookup
    # does) so indexing never needs to make a real network call; only the
    # unrelated pre-seeded "failed" entry should be cleared by the flag.
    import hashlib
    import json

    root = tmp_path / "lib"
    make_epub(dest=root / "Hacking by No Starch Press" / "EPUB" / "book.epub", isbn="9781593277505")
    seed_manifest(s3, BUCKET, root)
    cfg = write_config(tmp_path)

    cache_dir = tmp_path / "metadata" / "cache"
    cache_dir.mkdir(parents=True)
    hit_file = cache_dir / (hashlib.sha1(b"9781593277505").hexdigest() + ".json")
    hit_file.write_text(json.dumps({"found": True, "title": "Cached Title"}))
    miss_file = cache_dir / (hashlib.sha1(b"some-other-unresolved-book").hexdigest() + ".json")
    miss_file.write_text(json.dumps({"found": False}))

    rc = main(["index", "--config", str(cfg), "--retry-failed-enrichment"])

    assert rc == 0
    assert "Cleared 1 failed enrichment cache entries for retry" in capsys.readouterr().out
    assert hit_file.exists()  # successful lookups are left untouched
    assert not miss_file.exists()  # failed lookup cleared for retry


def test_google_books_api_key_env_var_is_forwarded_to_enricher(tmp_path, s3, make_epub, monkeypatch):
    # Stays offline: spies on the Enricher constructor instead of letting
    # any real Enricher (and therefore any real network call) run.
    import ebook_indexer.cli as cli_module

    root = tmp_path / "lib"
    make_epub(dest=root / "Hacking by No Starch Press" / "EPUB" / "book.epub")
    seed_manifest(s3, BUCKET, root)
    cfg = write_config(tmp_path)

    captured = {}

    class SpyEnricher:
        def __init__(self, cache_dir, **kwargs):
            captured.update(kwargs)

        def enrich(self, meta, fallback_title):
            pass

        def clear_failed_cache(self):
            return 0

    monkeypatch.setattr(cli_module, "Enricher", SpyEnricher)
    monkeypatch.setenv("GOOGLE_BOOKS_API_KEY", "env-key-456")

    rc = main(["index", "--config", str(cfg)])

    assert rc == 0
    assert captured.get("google_books_api_key") == "env-key-456"


def test_missing_api_key_env_var_passes_none(tmp_path, s3, make_epub, monkeypatch):
    import ebook_indexer.cli as cli_module

    root = tmp_path / "lib"
    make_epub(dest=root / "Hacking by No Starch Press" / "EPUB" / "book.epub")
    seed_manifest(s3, BUCKET, root)
    cfg = write_config(tmp_path)

    captured = {}

    class SpyEnricher:
        def __init__(self, cache_dir, **kwargs):
            captured.update(kwargs)

        def enrich(self, meta, fallback_title):
            pass

        def clear_failed_cache(self):
            return 0

    monkeypatch.setattr(cli_module, "Enricher", SpyEnricher)
    monkeypatch.delenv("GOOGLE_BOOKS_API_KEY", raising=False)

    rc = main(["index", "--config", str(cfg)])

    assert rc == 0
    assert captured.get("google_books_api_key") is None


def test_ingest_models_requires_models_inbox_root(tmp_path, seeded, capsys):
    assert main(["ingest-models", "--config", str(seeded)]) == 2
    assert "models_inbox_root" in capsys.readouterr().err


def test_ingest_models_refuses_missing_manifest(tmp_path, s3, capsys):
    inbox = tmp_path / "models"
    inbox.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"models_inbox_root": str(inbox), "output_dir": "out",
                                   "metadata_dir": "metadata", "books_bucket": BUCKET}))
    assert main(["ingest-models", "--config", str(cfg)]) == 2
    assert "manifest" in capsys.readouterr().err


def test_ingest_models_prints_report(tmp_path, s3, capsys):
    import zipfile
    from ebook_indexer.manifest import Manifest, save_manifest
    inbox = tmp_path / "models"
    (inbox / "Coll").mkdir(parents=True)
    with zipfile.ZipFile(inbox / "Coll" / "Goblin.zip", "w") as zf:
        zf.writestr("a.stl", "solid a\nendsolid a\n")
    (inbox / "stray.txt").write_text("x")
    save_manifest(s3, BUCKET, Manifest())
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"models_inbox_root": str(inbox), "output_dir": "out",
                                   "metadata_dir": "metadata", "books_bucket": BUCKET}))
    rc = main(["ingest-models", "--config", str(cfg)])
    cap = capsys.readouterr()
    assert rc == 0  # a stray file is a warning: it must not stop the publish
    for line in ("added: 1", "updated: 0", "duplicates: 0", "previews updated: 0"):
        assert line in cap.out
    assert "warning: stray.txt: not a set" in cap.err and "failed" not in cap.err
    assert (BUCKET, "models/Coll/Goblin.zip") in s3.objects


def test_ingest_models_real_failure_exits_1(tmp_path, s3, capsys):
    from ebook_indexer.manifest import Manifest, save_manifest
    inbox = tmp_path / "models"
    (inbox / "Coll").mkdir(parents=True)
    (inbox / "Coll" / "Broken.zip").write_bytes(b"not a zip")
    (inbox / "stray.txt").write_text("x")
    save_manifest(s3, BUCKET, Manifest())
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"models_inbox_root": str(inbox), "output_dir": "out",
                                   "metadata_dir": "metadata", "books_bucket": BUCKET}))
    assert main(["ingest-models", "--config", str(cfg)]) == 1
    err = capsys.readouterr().err
    assert "failed: Coll/Broken.zip:" in err and "warning: stray.txt: not a set" in err


def test_index_includes_models(tmp_path, seeded, s3):
    from ebook_indexer.group import book_id, normalize_name
    from ebook_indexer.manifest import ManifestEntry, cover_key, load_manifest, save_manifest
    manifest = load_manifest(s3, BUCKET)
    rel = "models/Coll/deep_one.zip"
    sha = "c" * 64
    manifest.entries[rel] = ManifestEntry(
        id=book_id("Coll", normalize_name("deep_one")), kind="model", bundle="Coll", rel_path=rel,
        format="zip", size=9, sha256=sha, s3_key=rel, added_at="2026-02-03", updated_at=None,
        meta={"title": "Deep One", "has_cover": True, "part_count": 2, "file_types": [".stl"]})
    save_manifest(s3, BUCKET, manifest)
    from ebook_indexer.covers import thumbnail_webp
    from PIL import Image
    import io
    buf = io.BytesIO(); Image.new("RGB", (8, 8), "red").save(buf, "PNG")
    s3.objects[(BUCKET, cover_key(sha))] = (thumbnail_webp(buf.getvalue()), '"e"')
    assert main(["index", "--config", str(seeded), "--skip-enrich"]) == 0
    data = json.loads((tmp_path / "out" / "catalog.json").read_text())
    assert len(data["books"]) == 2
    (m,) = [b for b in data["books"] if b.get("kind") == "model"]
    assert m["model"]["partCount"] == 2 and m["formats"][0]["s3Key"] == rel
    import hashlib
    name = f"{m['id']}-{hashlib.sha256(s3.objects[(BUCKET, cover_key(sha))][0]).hexdigest()[:12]}.webp"
    assert m["coverUrl"] == f"/covers/{name}"
    assert (tmp_path / "out" / "covers" / name).exists()
    assert "kind" not in [b for b in data["books"] if b.get("kind") != "model"][0]
    added = json.loads((tmp_path / "metadata" / "added.json").read_text())
    assert added[m["id"]] == "2026-02-03" and len(added) == 2


def test_index_keeps_book_cover_when_a_model_id_collides(tmp_path, seeded, s3, capsys):
    from ebook_indexer.manifest import ManifestEntry, cover_key, load_manifest, save_manifest
    manifest = load_manifest(s3, BUCKET)
    (book,) = manifest.entries.values()
    rel = "models/Coll/clash.zip"
    manifest.entries[rel] = ManifestEntry(
        id=book.id, kind="model", bundle="Coll", rel_path=rel, format="zip", size=9,
        sha256="d" * 64, s3_key=rel, added_at="2026-02-03", updated_at=None,
        meta={"title": "Clash", "has_cover": True, "part_count": 1, "file_types": [".stl"]})
    save_manifest(s3, BUCKET, manifest)
    s3.objects[(BUCKET, cover_key("d" * 64))] = (b"model preview", '"m"')
    assert main(["index", "--config", str(seeded), "--skip-enrich"]) == 0
    data = json.loads((tmp_path / "out" / "catalog.json").read_text())
    assert [b.get("kind", "book") for b in data["books"]] == ["book"]
    assert "id collides" in capsys.readouterr().err
    covers = list((tmp_path / "out" / "covers").iterdir())
    assert all(p.read_bytes() != b"model preview" for p in covers)
