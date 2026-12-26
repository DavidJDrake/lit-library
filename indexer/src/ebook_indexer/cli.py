import argparse
import os
import sys
from datetime import date
from pathlib import Path

from botocore.exceptions import ClientError

from .catalog import write_outputs
from .config import load_config
from .enrich import Enricher
from .grouping_report import render_report
from .ingest import ingest_inbox
from .manifest import Manifest, ManifestConflict, ManifestMissing, cover_key, load_manifest
from .pipeline import build_books, records_from_manifest
from .publish import invalidate_catalog, publish_site
from .remove import remove_items

OVERRIDES_STUB = """\
# Manual metadata overrides. Keyed by book id (from catalog.json).
# Editable fields: category, title, authors, year, publisher, description.
# Valid categories: Tech & Programming, Security & Hacking, Fiction,
#   Comics, TTRPG, Certification, Other/Lifestyle
# Example:
# 0123456789abcdef:
#   category: Fiction
#   title: Better Title
"""


def _seed_overrides_stub(path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(OVERRIDES_STUB)


def _load_or_refuse(s3, bucket: str, what: str, allow_empty: bool = False) -> Manifest | None:
    """The manifest, or None (after saying why) when it is missing, or empty and that matters.

    A wrong bucket or a run before migration must never turn into an empty catalogue.
    """
    try:
        manifest = load_manifest(s3, bucket)
    except ManifestMissing:
        manifest = None
    if manifest is None or not (manifest.entries or allow_empty):
        state = "missing" if allow_empty else "missing or empty"
        print(f"refusing to {what}: manifest {state} in {bucket}", file=sys.stderr)
        return None
    return manifest


def _cover_loader(s3, bucket: str):
    def load(sha256: str) -> bytes | None:
        try:
            return s3.get_object(Bucket=bucket, Key=cover_key(sha256))["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
    return load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ebook-indexer")
    sub = parser.add_subparsers(dest="command", required=True)

    p_index = sub.add_parser("index", help="build the catalog from the S3 manifest")
    p_index.add_argument("--config", required=True, type=Path)
    p_index.add_argument("--limit", type=int, default=None)
    p_index.add_argument("--skip-enrich", action="store_true")
    p_index.add_argument(
        "--retry-failed-enrichment",
        action="store_true",
        help="clear cached enrichment misses (not-found results) so this run "
             "re-attempts them; successful lookups are left untouched",
    )

    p_publish = sub.add_parser("publish", help="publish the catalog and covers to the site bucket")
    p_publish.add_argument("--config", required=True, type=Path)

    p_ingest = sub.add_parser(
        "ingest", help="upload new books from the inbox to S3 and record them in the manifest")
    p_ingest.add_argument("--config", required=True, type=Path)

    p_remove = sub.add_parser("remove", help="remove a book from S3 and the manifest, by id or path")
    p_remove.add_argument("--config", required=True, type=Path)
    p_remove.add_argument("target", help="book id, or rel_path as shown in the manifest")

    p_report = sub.add_parser(
        "grouping-report",
        help="preview how copies group into cards, from the manifest "
             "(writes <output_dir>/grouping-report.md)",
    )
    p_report.add_argument("--config", required=True, type=Path)

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if not cfg.books_bucket and args.command != "publish":
        print("books_bucket must be set in config", file=sys.stderr)
        return 2

    s3 = None
    if args.command in ("index", "ingest", "remove", "grouping-report"):
        import boto3

        s3 = boto3.client("s3", region_name=cfg.aws_region)

    if args.command == "ingest":
        if cfg.inbox_root is None:
            print("inbox_root must be set in config", file=sys.stderr)
            return 2
        manifest = _load_or_refuse(s3, cfg.books_bucket, "ingest", allow_empty=True)
        if manifest is None:
            return 2
        try:
            report = ingest_inbox(cfg.inbox_root, s3, cfg.books_bucket, manifest,
                                  date.today().isoformat())
        except ManifestConflict as exc:
            print(f"manifest conflict: {exc}; re-run ingest", file=sys.stderr)
            return 1
        print(f"added: {len(report.added)}")
        print(f"updated: {len(report.updated)}")
        print(f"duplicates: {len(report.duplicates)}")
        for new, old in report.likely_replacements:
            print(f"likely replacement: {new} (existing: {old}) \u2014 remove the old one with `remove`")
        for rel_path, reason in report.failed:
            print(f"failed: {rel_path}: {reason}", file=sys.stderr)
        return 1 if report.failed else 0

    if args.command == "remove":
        manifest = _load_or_refuse(s3, cfg.books_bucket, "remove", allow_empty=True)
        if manifest is None:
            return 2
        try:
            removed = remove_items(s3, cfg.books_bucket, manifest, args.target)
        except (KeyError, ValueError) as exc:
            print(str(exc.args[0]) if exc.args else str(exc), file=sys.stderr)
            return 2
        except ManifestConflict as exc:
            for rel_path in getattr(exc, "removed", []):
                print(f"removed from S3 (manifest not updated): {rel_path}", file=sys.stderr)
            print(f"manifest conflict: {exc}; re-run remove", file=sys.stderr)
            return 1
        for rel_path in removed:
            print(f"removed: {rel_path}")
        return 0

    if args.command == "index":
        manifest = _load_or_refuse(s3, cfg.books_bucket, "index")
        if manifest is None:
            return 2
        _seed_overrides_stub(cfg.metadata_dir / "overrides.yaml")
        enricher = None
        if not args.skip_enrich:
            enricher = Enricher(
                cfg.metadata_dir / "cache",
                google_books_api_key=os.environ.get("GOOGLE_BOOKS_API_KEY") or None,
            )
            if args.retry_failed_enrichment:
                n = enricher.clear_failed_cache()
                print(f"Cleared {n} failed enrichment cache entries for retry")
        books, covers = build_books(
            records_from_manifest(manifest, _cover_loader(s3, cfg.books_bucket)),
            overrides_path=cfg.metadata_dir / "overrides.yaml",
            added_path=cfg.metadata_dir / "added.json",
            enricher=enricher,
            limit=args.limit,
        )
        catalog_path = write_outputs(books, covers, cfg.output_dir)
        n_covers = sum(1 for b in books if b.cover_url)
        print(f"Indexed {len(books)} books ({n_covers} with covers) -> {catalog_path}")
        return 0

    if args.command == "publish":
        if not cfg.books_bucket or not cfg.site_bucket:
            print("books_bucket and site_bucket must be set in config", file=sys.stderr)
            return 2
        import boto3

        s3 = boto3.client("s3", region_name=cfg.aws_region)
        cf = boto3.client("cloudfront", region_name=cfg.aws_region)
        m = publish_site(s3, cfg.site_bucket, cfg.output_dir)
        invalidate_catalog(cf, cfg.cloudfront_distribution_id)
        print(f"Published {m} site objects")
        return 0

    if args.command == "grouping-report":
        manifest = _load_or_refuse(s3, cfg.books_bucket, "grouping-report")
        if manifest is None:
            return 2
        captured: dict = {}
        books, _ = build_books(
            records_from_manifest(manifest, lambda sha: None),
            overrides_path=cfg.metadata_dir / "overrides.yaml",
            added_path=cfg.metadata_dir / "added.json",
            enricher=Enricher(cfg.metadata_dir / "cache", offline=True),
            write_added=False,
            with_covers=False,
            on_grouped=lambda grouping, changes: captured.update(grouping=grouping, changes=changes),
        )
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        path = cfg.output_dir / "grouping-report.md"
        path.write_text(render_report(books, captured["grouping"], captured["changes"]))
        editions = len({b.edition_id for b in books})
        works = len({b.work_id for b in books})
        print(f"{len(books)} copies -> {editions} editions -> {works} cards; wrote {path}")
        return 0

    return 1
