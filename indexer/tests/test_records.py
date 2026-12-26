import shutil

from ebook_indexer.hashes import HashCache
from ebook_indexer.manifest import Manifest, ManifestEntry, meta_to_dict
from ebook_indexer.pipeline import build_books, records_from_disk, records_from_manifest
from tests.test_pipeline import make_library


def _manifest_from(records):
    entries, covers = {}, {}
    for r in records:
        f = r.file
        entries[f.rel_path] = ManifestEntry(
            id=f.rel_path, kind="book", bundle=f.bundle, rel_path=f.rel_path, format=f.format,
            size=f.size, sha256=r.sha256, s3_key=f"books/{f.rel_path}",
            added_at="2026-01-01", updated_at=None, meta=meta_to_dict(r.meta))
        if r.meta.cover is not None:
            covers[r.sha256] = r.meta.cover
    return Manifest(entries=entries, etag="e"), covers


def _summary(books):
    return [(b.id, b.title, b.authors, b.category, b.edition_id, b.work_id,
             [(f.type, f.size, f.s3_key) for f in b.formats]) for b in books]


def test_disk_and_manifest_records_build_identical_books(tmp_path, make_epub, make_pdf):
    root = make_library(tmp_path, make_epub, make_pdf)
    disk = records_from_disk(root, HashCache(None), extract_all=True)
    kw = dict(overrides_path=tmp_path / "overrides.yaml", added_path=tmp_path / "added.json",
              write_added=False)
    books_disk, covers_disk = build_books(disk, **kw)
    manifest, stored = _manifest_from(disk)
    books_man, covers_man = build_books(records_from_manifest(manifest, stored.get), **kw)
    assert _summary(books_man) == _summary(books_disk)
    assert set(covers_man) == set(covers_disk) and covers_disk


def test_manifest_records_need_no_files(tmp_path, make_epub, make_pdf):
    root = make_library(tmp_path, make_epub, make_pdf)
    manifest, stored = _manifest_from(records_from_disk(root, HashCache(None)))
    shutil.rmtree(root)
    books, covers = build_books(records_from_manifest(manifest, stored.get),
                                overrides_path=tmp_path / "overrides.yaml",
                                added_path=tmp_path / "added.json", write_added=False)
    assert len(books) == 2 and covers
    assert all(r.file.path is None for r in records_from_manifest(manifest, stored.get))


def test_cover_is_loaded_only_for_entries_with_a_cover(tmp_path, make_epub, make_pdf):
    root = make_library(tmp_path, make_epub, make_pdf)
    manifest, stored = _manifest_from(records_from_disk(root, HashCache(None)))
    asked = []
    records_from_manifest(manifest, lambda sha: asked.append(sha) or stored.get(sha))
    assert sorted(asked) == sorted(stored)


def test_records_from_disk_extracts_only_primaries_unless_extract_all(tmp_path, make_epub, make_pdf):
    root = make_library(tmp_path, make_epub, make_pdf)
    only = {r.file.format: r.meta.title for r in records_from_disk(root, HashCache(None))
            if r.file.rel_path.startswith("Hacking")}
    assert only["epub"] and only["pdf"] is None
    every = {r.file.format: r.meta.title for r in records_from_disk(root, HashCache(None), extract_all=True)
             if r.file.rel_path.startswith("Hacking")}
    assert every["pdf"]
