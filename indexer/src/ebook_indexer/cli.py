import argparse
import os
import sys
from datetime import date, datetime
from pathlib import Path

from botocore.exceptions import ClientError

from .catalog import build_catalog, write_outputs
from .model_catalog import build_models
from .config import load_config
from .enrich import Enricher
from .grouping_report import render_report
from .hashes import HashCache
from .ingest import ingest_inbox
from .jsonio import read_json_or, write_json_atomic
from .model_ingest import ingest_models
from .migrate import EmptyScan, diff_catalogs, migrate
from .manifest import Manifest, ManifestConflict, ManifestMissing, cover_key, load_manifest
from .pipeline import build_books, records_from_disk, records_from_manifest
from .publish import invalidate_catalog, publish_site
from .remove import remove_items
from .restore import RestoreError, apply_restore, list_all_versions, plan_restore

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

    p_models = sub.add_parser(
        "ingest-models", help="upload 3D-print model sets from the models inbox to S3")
    p_models.add_argument("--config", required=True, type=Path)

    p_remove = sub.add_parser("remove", help="remove a book from S3 and the manifest, by id or path")
    p_remove.add_argument("--config", required=True, type=Path)
    p_remove.add_argument("target", help="book id, or rel_path as shown in the manifest")

    p_report = sub.add_parser(
        "grouping-report",
        help="preview how copies group into cards, from the manifest "
             "(writes <output_dir>/grouping-report.md)",
    )
    p_report.add_argument("--config", required=True, type=Path)

    p_migrate = sub.add_parser(
        "migrate", help="one-off: upload the local library to S3 and build the first manifest")
    p_migrate.add_argument("--config", required=True, type=Path)
    p_migrate.add_argument("--apply", action="store_true",
                           help="upload and write the manifest (default: report only)")

    p_verify = sub.add_parser(
        "verify-migration", help="check the catalogue built from the manifest equals the one from disk")
    p_verify.add_argument("--config", required=True, type=Path)

    p_restore = sub.add_parser(
        "restore", help="roll the books bucket back to a point in time by copying versions forward")
    p_restore.add_argument("--config", required=True, type=Path)
    p_restore.add_argument("--to", required=True, dest="to",
                           help="ISO-8601 timestamp with a timezone, e.g. 2026-12-01T09:00:00Z")
    p_restore.add_argument("--apply", action="store_true",
                           help="perform the restore (default: print the plan)")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if not cfg.books_bucket and args.command != "publish":
        print("books_bucket must be set in config", file=sys.stderr)
        return 2

    s3 = None
    if args.command in ("index", "ingest", "ingest-models", "remove", "grouping-report", "migrate", "verify-migration", "restore"):
        import boto3

        s3 = boto3.client("s3", region_name=cfg.aws_region)

    if args.command in ("migrate", "verify-migration") and cfg.library_root is None:
        print("library_root must be set in config", file=sys.stderr)
        return 2

    if args.command == "restore":
        try:
            at = datetime.fromisoformat(args.to)
        except ValueError:
            print(f"--to is not an ISO-8601 timestamp: {args.to}", file=sys.stderr)
            return 2
        if at.tzinfo is None:
            print("--to needs a timezone (e.g. 2026-12-01T09:00:00Z or +10:00); "
                  "restoring to the wrong hour is a silent error", file=sys.stderr)
            return 2
        versions, markers = list_all_versions(s3, cfg.books_bucket)
        actions = plan_restore(versions, markers, at)
        def show(a):
            print(f"{a.action} {a.key} {a.version_id}" if a.version_id else f"{a.action} {a.key}")

        n_copy = sum(1 for a in actions if a.action == "copy-forward")
        counts = f"{n_copy} copy-forward, {len(actions) - n_copy} delete-marker"
        if any(a.key == "manifest/library.json" and a.action == "delete-marker" for a in actions):
            print("warning: this plan hides the manifest \u2014 is --to before the library existed?",
                  file=sys.stderr)
        if not args.apply:
            for a in actions:
                show(a)
            print(f"{counts} planned; re-run with --apply to perform them")
            return 0
        try:
            n = apply_restore(s3, cfg.books_bucket, actions, on_applied=show)
        except RestoreError as exc:
            print(f"restore failed after {exc.applied} of {len(actions)} action(s) applied: {exc}; "
                  "re-run to continue (the plan is recomputed)", file=sys.stderr)
            return 1
        print(f"Applied {n} action(s): {counts}.")
        print("Now run scripts/publish-new.sh to rebuild the site from the restored manifest.")
        return 0

    if args.command == "migrate":
        try:
            report = migrate(cfg.library_root, s3, cfg.books_bucket,
                             HashCache(cfg.metadata_dir / "hashes.json"),
                             date.today().isoformat(), args.apply,
                             added_path=cfg.metadata_dir / "added.json")
        except EmptyScan as exc:
            print(f"refusing to migrate: {exc}", file=sys.stderr)
            return 2
        except ManifestConflict as exc:
            print(f"refusing to migrate: {exc}", file=sys.stderr)
            return 1
        tense = "" if args.apply else "would be "
        print(f"{'applied' if args.apply else 'dry run (use --apply to upload)'}")
        print(f"matched: {report.matched}")
        print(f"uploaded: {len(report.uploaded)} ({tense}uploaded, missing from S3)")
        print(f"mismatched_reuploaded: {len(report.mismatched_reuploaded)}")
        print(f"extra_in_s3: {len(report.extra_in_s3)}")
        for key in report.mismatched_reuploaded:
            print(f"  mismatched: {key}")
        for key in report.extra_in_s3:
            print(f"  extra in S3 (not deleted): {key}")
        return 0

    if args.command == "verify-migration":
        manifest = _load_or_refuse(s3, cfg.books_bucket, "verify-migration")
        if manifest is None:
            return 2
        enricher = Enricher(cfg.metadata_dir / "cache", offline=True)
        kwargs = dict(overrides_path=cfg.metadata_dir / "overrides.yaml",
                      added_path=cfg.metadata_dir / "added.json",
                      enricher=enricher, write_added=False)
        disk_books, disk_covers = build_books(
            records_from_disk(cfg.library_root, HashCache(cfg.metadata_dir / "hashes.json")),
            **kwargs)
        man_books, man_covers = build_books(
            records_from_manifest(manifest, _cover_loader(s3, cfg.books_bucket)), **kwargs)
        diffs = diff_catalogs(build_catalog(disk_books, disk_covers),
                              build_catalog(man_books, man_covers))
        for d in diffs:
            print(d)
        print(f"{len(diffs)} difference(s)" if diffs else f"catalogues match ({len(disk_books)} books)")
        return 1 if diffs else 0

    if args.command == "ingest-models":
        if cfg.models_inbox_root is None:
            print("models_inbox_root must be set in config", file=sys.stderr)
            return 2
        if not cfg.models_inbox_root.is_dir():
            print(f"models_inbox_root {cfg.models_inbox_root} does not exist or is not a directory; "
                  "create it or fix models_inbox_root in the config", file=sys.stderr)
            return 2
        manifest = _load_or_refuse(s3, cfg.books_bucket, "ingest-models", allow_empty=True)
        if manifest is None:
            return 2
        try:
            report = ingest_models(cfg.models_inbox_root, s3, cfg.books_bucket, manifest,
                                   date.today().isoformat())
        except ManifestConflict as exc:
            print(f"manifest conflict: {exc}; re-run ingest-models", file=sys.stderr)
            return 1
        print(f"added: {len(report.added)}")
        print(f"updated: {len(report.updated)}")
        print(f"duplicates: {len(report.duplicates)}")
        print(f"previews updated: {len(report.previews_updated)}")
        for path, reason in report.warnings:
            print(f"warning: {path}: {reason}", file=sys.stderr)
        for path, reason in report.failed:
            print(f"failed: {path}: {reason}", file=sys.stderr)
        return 1 if report.failed else 0  # warnings (a stray file...) never stop the publish

    if args.command == "ingest":
        if cfg.inbox_root is None:
            print("inbox_root must be set in config", file=sys.stderr)
            return 2
        if not cfg.inbox_root.is_dir():
            print(f"inbox_root {cfg.inbox_root} does not exist or is not a directory; "
                  "create it or fix inbox_root in the config", file=sys.stderr)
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
        # Model ids go into the same added.json build_books just wrote, for the notifier.
        added_path = cfg.metadata_dir / "added.json"
        added = read_json_or(added_path, {})
        models, model_covers = build_models(
            manifest, cfg.metadata_dir / "models-overrides.yaml", added,
            _cover_loader(s3, cfg.books_bucket))
        # ingest refuses id collisions, but a model must never take over a book's id (its cover,
        # its download), so one that does anyway is left out of the catalogue.
        book_ids = {b.id for b in books}
        for m in [m for m in models if m.id in book_ids]:
            print(f"warning: model {m.formats[0].rel_path} left out: id collides with a book ({m.id})",
                  file=sys.stderr)
            models.remove(m)
            model_covers.pop(m.id, None)
        assert not (covers.keys() & model_covers.keys())
        if models:
            write_json_atomic(added_path, added)
        catalog_path = write_outputs(books + models, {**covers, **model_covers}, cfg.output_dir)
        n_covers = sum(1 for b in books if b.cover_url)
        print(f"Indexed {len(books)} books ({n_covers} with covers) -> {catalog_path}")
        if models:
            print(f"Indexed {len(models)} models ({sum(1 for b in models if b.cover_url)} with previews)")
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
