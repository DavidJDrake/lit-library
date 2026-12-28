import re
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path, PurePosixPath

from .categorize import apply_overrides, derive_category, load_overrides, override_isbn
from .covers import thumbnail_webp
from .enrich import Enricher
from .extract_archive import classify_archive
from .extract_epub import extract_epub
from .extract_pdf import extract_pdf
from .group import group_files
from .hashes import HashCache
from .jsonio import read_json_or, write_json_atomic
from .manifest import Manifest, meta_from_dict
from .models import Book, BookFormat, ExtractedMeta, ScannedFile, SourceRecord
from .scan import scan_library
from .works import CategoryChange, CopyRecord, Grouping, group_copies, settle_categories


def prettify(stem: str) -> str:
    s = re.sub(r"[_\-]+", " ", stem)
    s = re.sub(r"\s+", " ", s).strip()
    return s.title() if s == s.lower() else s


def extract_file(f: ScannedFile) -> ExtractedMeta:
    if f.format == "epub":
        return extract_epub(f.path)
    if f.format == "pdf":
        return extract_pdf(f.path)
    meta = ExtractedMeta()
    meta.archive_kind = classify_archive(f.path, f.format)
    return meta


def records_from_disk(root: Path, hash_cache: HashCache,
                      extract_all: bool = False) -> list[SourceRecord]:
    """Scan root, hash every file and extract each group's primary (or every file)."""
    groups = group_files(scan_library(root))
    records: list[SourceRecord] = []
    # Saved however the scan ends, so an interrupted run keeps the files it hashed; entries for
    # unseen files are dropped only after a complete scan.
    complete = False
    try:
        for _, files in sorted(groups.items(), key=lambda kv: kv[1][0].rel_path):
            for i, f in enumerate(files):
                meta = extract_file(f) if (i == 0 or extract_all) else ExtractedMeta()
                records.append(SourceRecord(f, meta, hash_cache.sha256(f.path, f.rel_path)))
        complete = True
    finally:
        # Checked before the save is attempted: inside the except below, sys.exc_info()
        # would report the save's own exception, not whatever this finally was already
        # unwinding for.
        scan_failed = sys.exc_info()[0] is not None
        try:
            hash_cache.save(prune=complete)
        except Exception as save_error:
            # A scan failure already propagating out of this finally is what matters; a
            # save failure on top of it would otherwise replace it as the one the caller
            # sees. Report the save failure without hiding the original.
            if not scan_failed:
                raise
            print(f"warning: could not save the hash cache: {save_error}", file=sys.stderr)
    for warning in hash_cache.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if hash_cache.hashed:
        print(f"hashed {hash_cache.hashed} new or changed file(s)")
    return records


def records_from_manifest(manifest: Manifest,
                          load_cover: Callable[[str], bytes | None]) -> list[SourceRecord]:
    records = []
    for rel_path in sorted(manifest.entries):
        e = manifest.entries[rel_path]
        if e.kind != "book":
            continue
        meta = meta_from_dict(e.meta)
        if e.meta.get("has_cover"):
            meta.cover = load_cover(e.sha256)
        records.append(SourceRecord(
            ScannedFile(path=None, rel_path=e.rel_path, bundle=e.bundle, format=e.format, size=e.size),
            meta, e.sha256))
    return records


def _publisher_from_bundle(bundle: str) -> str | None:
    m = re.search(r"\bby (.+)$", bundle, re.IGNORECASE)
    return m.group(1).strip() if m else None


def build_books(records: list[SourceRecord], overrides_path: Path,
                added_path: Path, enricher: Enricher | None = None,
                limit: int | None = None,
                write_added: bool = True, with_covers: bool = True,
                on_grouped: Callable[[Grouping, list[CategoryChange]], None] | None = None,
                ) -> tuple[list[Book], dict[str, bytes]]:
    by_path = {r.file.rel_path: r for r in records}
    groups = group_files([r.file for r in records])
    overrides = load_overrides(overrides_path)
    added = read_json_or(added_path, {})
    today = date.today().isoformat()

    books: list[Book] = []
    covers: dict[str, bytes] = {}
    isbns: dict[str, str | None] = {}
    file_hashes: dict[str, frozenset[str]] = {}
    for bid, files in sorted(groups.items(), key=lambda kv: kv[1][0].rel_path):
        if limit is not None and len(books) >= limit:
            break
        primary = files[0]  # epub-first ordering from group_files
        meta = by_path[primary.rel_path].meta
        meta.isbn = override_isbn(overrides, bid, meta.isbn)
        stem = PurePosixPath(primary.rel_path).stem
        fallback_title = prettify(stem)
        if enricher is not None:
            enricher.enrich(meta, fallback_title)
        book = Book(
            id=bid,
            title=meta.title or fallback_title,
            authors=meta.authors,
            description=meta.description,
            category=derive_category(primary.bundle, meta.subjects,
                                     [f.format for f in files], meta.archive_kind),
            subjects=meta.subjects,
            publisher=meta.publisher or _publisher_from_bundle(primary.bundle),
            bundle=primary.bundle,
            year=meta.year,
            formats=[BookFormat(type=f.format, size=f.size,
                                s3_key=f"books/{f.rel_path}", rel_path=f.rel_path)
                     for f in files],
            cover_url=None,  # set by catalog.write_outputs when a cover exists
            added_at=added.get(bid, today),
        )
        apply_overrides(book, overrides)
        isbns[bid] = meta.isbn
        file_hashes[bid] = frozenset(
            h for f in files if (h := by_path[f.rel_path].sha256) is not None
        )
        if with_covers and meta.cover:
            thumb = thumbnail_webp(meta.cover)
            if thumb:
                covers[bid] = thumb
        added.setdefault(bid, today)
        books.append(book)

    # Grouping reads titles and authors after overrides, so a corrected title groups correctly.
    work_overrides = {k: str(v["work"]) for k, v in overrides.items() if isinstance(v, dict) and v.get("work")}
    grouping = group_copies([
        CopyRecord(id=b.id, bundle=b.bundle, title=b.title, authors=tuple(b.authors),
                   formats=frozenset(f.type for f in b.formats), file_hashes=file_hashes[b.id],
                   isbn=isbns[b.id], added_at=b.added_at)
        for b in books
    ], work_overrides)
    for b in books:
        b.edition_id = grouping.edition_id[b.id]
        b.work_id = grouping.work_id[b.id]
        b.work_links = grouping.work_links.get(b.id, []) if b.id == b.edition_id else []
    changes = settle_categories(books, overrides)

    for warning in grouping.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if on_grouped is not None:
        on_grouped(grouping, changes)
    if write_added:
        write_json_atomic(added_path, added)
    return books, covers
