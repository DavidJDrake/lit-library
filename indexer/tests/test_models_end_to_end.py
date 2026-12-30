"""Offline end-to-end: ingest-models then index through cli.main, against an in-memory S3."""
import io
import json
import zipfile

import pytest
import yaml
from PIL import Image

from ebook_indexer.cli import main
from ebook_indexer.manifest import load_manifest
from s3fakes import FakeS3, seed_manifest

BUCKET = "books-bkt"


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake)
    return fake


def test_ingest_models_then_index(tmp_path, s3, make_epub):
    src = tmp_path / "src"
    make_epub(dest=src / "Hacking by No Starch Press" / "EPUB" / "attacking_network_protocols.epub")
    seed_manifest(s3, BUCKET, src)
    book_before = load_manifest(s3, BUCKET).entries
    (book_rel,) = book_before

    inbox = tmp_path / "models"
    coll = inbox / "Acme Minis"
    coll.mkdir(parents=True)
    with zipfile.ZipFile(coll / "Goblin_King.zip", "w") as zf:
        zf.writestr("body.stl", "solid x\nendsolid x\n")
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(buf, format="PNG")
    (coll / "Goblin_King.png").write_bytes(buf.getvalue())
    folder = coll / "Ruined_Tower"
    (folder / "sub").mkdir(parents=True)
    (folder / "tower.stl").write_text("solid t\nendsolid t\n")
    (folder / "sub" / "base.3mf").write_bytes(b"3mf")

    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({
        "models_inbox_root": str(inbox), "output_dir": "out", "metadata_dir": "metadata",
        "aws_region": "us-east-1", "books_bucket": BUCKET, "site_bucket": "",
        "cloudfront_distribution_id": ""}))

    assert main(["ingest-models", "--config", str(cfg)]) == 0
    assert main(["index", "--config", str(cfg), "--skip-enrich"]) == 0

    data = json.loads((tmp_path / "out" / "catalog.json").read_text())
    models = {b["title"]: b for b in data["books"] if b.get("kind") == "model"}
    assert set(models) == {"Goblin King", "Ruined Tower"}
    assert models["Goblin King"]["coverUrl"]
    assert models["Goblin King"]["formats"][0]["s3Key"] == "models/Acme Minis/Goblin_King.zip"
    assert models["Ruined Tower"]["formats"][0]["type"] == "zip"
    books = [b for b in data["books"] if b.get("kind") != "model"]
    assert len(books) == 1 and "kind" not in books[0]
    after = load_manifest(s3, BUCKET).entries
    assert after[book_rel] == book_before[book_rel]
    assert {r for r, e in after.items() if e.kind == "model"} == {
        "models/Acme Minis/Goblin_King.zip", "models/Acme Minis/Ruined_Tower.zip"}
    assert list(inbox.iterdir()) == []
