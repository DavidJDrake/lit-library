# S3 as the Library's Only Home — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make a manifest in S3, not the local disk, the record of Lit's library; add files through an inbox that uploads, verifies and deletes locally; protect S3 against destruction.

**Architecture:** A `library.json` manifest in the books bucket holds one entry per file with everything the pipeline used to read from disk (metadata, sha256, a stored cover thumbnail). `build_books` is refactored to consume source records, produced either from the manifest (normal runs) or from disk (inbox and one-off migration). Removal, restore and parity are explicit commands; the scan-based `sync_books`/`prune` path is retired. Infra adds a weekly Object Lock retention extender and a publish-only IAM user.

**Tech Stack:** Python 3.11 indexer (boto3, pytest, offline fakes), AWS CDK TypeScript + Node 22 Lambdas (vitest), bash scripts.

**Spec:** `docs/superpowers/specs/2026-12-26-s3-master-library-design.md`

## Global Constraints

- IDs never change: `book_id(bundle, normalize_name(filename))` from `group.py`; every existing S3 key stays `books/<rel_path>`.
- Manifest key: `manifest/library.json` in the books bucket. Stored cover thumbnails: `manifest/covers/<sha256>.webp` (the 400px WebP `thumbnail_webp` makes).
- Every manifest entry has `kind` (`"book"` now; `"model"` reserved for project 2). Restore and the publisher policy cover prefixes `books/`, `models/`, `manifest/`.
- Uploads use `StorageClass=INTELLIGENT_TIERING` and `ChecksumAlgorithm=SHA256`, and set object metadata `sha256=<hex>`.
- No code path deletes an S3 object version (`DeleteObjectVersion`), and no code path removes or overwrites an S3 object because a local file is missing.
- Object Lock: compliance mode; the extender keeps every current version's retain-until at least now + 30 days, setting it to now + 37 days.
- Publishing runs as IAM user `lit-publisher` (keys in `pass`, never in a repo file or settings file); it is explicitly denied `s3:DeleteObjectVersion`, `s3:DeleteBucket`, `s3:PutBucketVersioning`, `s3:PutLifecycleConfiguration`, `s3:PutBucketObjectLockConfiguration`, `s3:PutBucketPolicy`, `s3:DeleteBucketPolicy`, `s3:PutObjectRetention`, `s3:BypassGovernanceRetention`.
- Nothing in this plan deploys, changes IAM in the live account, enables Object Lock, or deletes local files. Those are Jay's runbook steps (Task 10) or need his explicit OK.
- Tests stay offline (fakes, no moto, no network), in the existing style.

## Review Focus

1. **An empty or unreachable manifest.** A wrong bucket, a missing manifest or a first run before migration must never publish an empty catalogue over the live one. `index` refuses with exit code 2 (Task 5).
2. **A multi-GB upload interrupted halfway.** The local file stays, the manifest entry isn't written, and a re-run finishes the job without creating duplicates (Task 3).
3. **A stale manifest ETag.** Two runs, or a run racing a restore, must fail with `ManifestConflict` and lose no entries (Tasks 1 and 3).
4. **Files of 5 GB or more during restore.** `copy_object` can't copy them, so use the managed `s3.copy` (Task 7).
5. **Non-ASCII and odd characters in bundle and file names**, such as `Café – Vol. 2 (2nd ed.).epub`. Those keys must round-trip through the manifest, upload and restore unchanged (Tasks 1 and 3).

---

### Task 1: Manifest model and store

**Files:**
- Create: `indexer/src/ebook_indexer/manifest.py`
- Test: `indexer/tests/test_manifest.py`

**Interfaces:**
- Produces:
  - `MANIFEST_KEY = "manifest/library.json"`, `cover_key(sha256: str) -> str` (`"manifest/covers/<sha>.webp"`)
  - `@dataclass ManifestEntry`: `id: str, kind: str, bundle: str, rel_path: str, format: str, size: int, sha256: str, s3_key: str, added_at: str, updated_at: str | None, meta: dict` (the `ExtractedMeta` fields minus `cover`, plus `has_cover: bool`)
  - `@dataclass Manifest`: `entries: dict[str, ManifestEntry]` (keyed by `rel_path`), `etag: str | None`; methods `by_sha256() -> dict[str, ManifestEntry]`, `ids() -> set[str]`
  - `class ManifestConflict(Exception)`, `class ManifestMissing(Exception)`
  - `load_manifest(s3, bucket: str) -> Manifest` raises `ManifestMissing` on NoSuchKey
  - `save_manifest(s3, bucket: str, manifest: Manifest) -> str` writes with `IfMatch=etag`, or `IfNoneMatch="*"` when `etag is None`. On HTTP 412 or `ConditionalRequestFailed` it raises `ManifestConflict`. It returns the new ETag and sets `manifest.etag`.
  - `meta_to_dict(meta: ExtractedMeta) -> dict`, `meta_from_dict(d: dict) -> ExtractedMeta` (`cover` is always None)

- [ ] **Step 1: Write failing tests** in `test_manifest.py`, using a `FakeS3` that stores bodies and ETags and honours `IfMatch`/`IfNoneMatch` by raising `botocore.exceptions.ClientError` with code `PreconditionFailed` and HTTP status 412:
  - `test_round_trip_preserves_entries_and_unicode_paths`: save then load an entry with `rel_path="Café – Vol. 2/EPUB/Café – Vol. 2 (2nd ed.).epub"`. All fields are equal.
  - `test_first_save_requires_absent_object`: saving with `etag=None` when the object exists raises `ManifestConflict`.
  - `test_stale_etag_conflicts`: two loads, both save, and the second raises `ManifestConflict`. The stored entries equal the first save's.
  - `test_load_missing_raises`: an empty bucket raises `ManifestMissing`.
  - `test_meta_round_trip_drops_cover`: `meta_from_dict(meta_to_dict(m))` equals `m` with `cover=None`.
- [ ] **Step 2:** `cd indexer && .venv/bin/python -m pytest tests/test_manifest.py -v`. Expected: FAIL (module not found).
- [ ] **Step 3:** Implement `manifest.py`. The JSON body is `{"version": 1, "entries": [...]}`, sorted by `rel_path`, written with `ensure_ascii=False`, `ContentType="application/json"`.
- [ ] **Step 4:** Re-run. Expected: PASS.
- [ ] **Step 5:** Commit: `git add indexer/src/ebook_indexer/manifest.py indexer/tests/test_manifest.py && git commit -m "feat(indexer): S3 manifest model with conditional writes"`

### Task 2: Pipeline runs on source records

**Files:**
- Modify: `indexer/src/ebook_indexer/pipeline.py` (`build_books`, `_extract`)
- Modify: `indexer/src/ebook_indexer/models.py` (add `SourceRecord`)
- Test: `indexer/tests/test_pipeline.py` (adapt existing), `indexer/tests/test_records.py`

**Interfaces:**
- Consumes: `Manifest`, `ManifestEntry`, `meta_from_dict`, `cover_key` (Task 1)
- Produces:
  - `@dataclass(frozen=True) SourceRecord`: `file: ScannedFile` (`path` may be `None` for manifest records), `meta: ExtractedMeta`, `sha256: str | None`
  - `extract_file(f: ScannedFile) -> ExtractedMeta` (today's `_extract`, renamed and made public)
  - `records_from_disk(root: Path, hash_cache: HashCache, extract_all: bool = False) -> list[SourceRecord]`. It extracts the primary file of each group, or every file when `extract_all`.
  - `records_from_manifest(manifest: Manifest, load_cover: Callable[[str], bytes | None]) -> list[SourceRecord]`. `load_cover(sha256)` is called only for entries with `has_cover`.
  - `build_books(records: list[SourceRecord], overrides_path, added_path, enricher=None, limit=None, write_added=True, with_covers=True, on_grouped=None) -> tuple[list[Book], dict[str, bytes]]`. Grouping, enrichment, overrides, works and categories are unchanged. Each group's primary is its first record in `group_files` order. File hashes come from `record.sha256`.
- Change `ScannedFile.path` to `Path | None`.

- [ ] **Step 1: Write failing tests.**
  - In `test_records.py`, `test_disk_and_manifest_records_build_identical_books`: build a library with `make_library` (from `test_pipeline.py`). Build books from `records_from_disk`. Then convert those records to a `Manifest`, with covers held in a dict keyed by sha, and build from `records_from_manifest`. Assert the two results have equal `id, title, authors, category, edition_id, work_id, formats` lists and the same cover ids.
  - Also `test_manifest_records_need_no_files`: delete the library directory before `build_books` on manifest records, and assert it still succeeds.
  - In `test_pipeline.py`, replace `build_books(root=...)` calls with `build_books(records_from_disk(root, HashCache(None)), ...)`. Keep their assertions unchanged.
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_records.py tests/test_pipeline.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. `HashCache` handling (save and prune) moves into `records_from_disk`. `build_books` no longer touches the disk.
- [ ] **Step 4:** Run the whole suite: `.venv/bin/python -m pytest -q`. Expected: all pass, with the same count as before plus the new tests.
- [ ] **Step 5:** Commit: `git commit -am "refactor(indexer): build books from source records (disk or manifest)"` (add `test_records.py` first).

### Task 3: Inbox ingest

**Files:**
- Create: `indexer/src/ebook_indexer/ingest.py`
- Test: `indexer/tests/test_ingest.py`

**Interfaces:**
- Consumes: Task 1 (`Manifest`, `save_manifest`, `cover_key`, `ManifestConflict`), Task 2 (`extract_file`), `scan_library`, `book_id`, `normalize_name`, `thumbnail_webp`, `HashCache`
- Produces:
  - `@dataclass IngestReport`: `added: list[str]`, `updated: list[str]`, `duplicates: list[tuple[str, str]]` (inbox rel_path, existing rel_path), `likely_replacements: list[tuple[str, str]]` (new rel_path, existing rel_path), `failed: list[tuple[str, str]]` (rel_path, reason)
  - `ingest_inbox(inbox: Path, s3, bucket: str, manifest: Manifest, today: str) -> IngestReport`

Behaviour for each scanned file, in `rel_path` order:
1. Compute its sha256. If that sha is already in the manifest, it's a duplicate: record it, delete the local file, and continue.
2. Extract metadata and thumbnail the cover.
3. `upload_file` to `books/<rel_path>` with the Global Constraints ExtraArgs.
4. `head_object`. Verify that `ContentLength == size` and `Metadata["sha256"]` matches. On a mismatch, record it as failed and keep the file.
5. Put the cover thumbnail at `cover_key(sha)` if there is one.
6. Upsert the entry. An existing `rel_path` is an update: keep its `added_at` and set `updated_at=today`.
7. `save_manifest`.
8. Only then delete the local file.
9. A new `rel_path` in an existing bundle with the same format whose `normalize_name` of the title equals an existing entry's goes into `likely_replacements`.

After the loop, remove now-empty directories under the inbox. Any exception in steps 2–7 for one file records that file as failed and moves to the next, except `ManifestConflict`, which re-raises immediately.

- [ ] **Step 1: Write failing tests**, using a `FakeS3` that supports `upload_file`, `head_object`, `put_object` and conditional puts, plus a switch to fail `upload_file` for one key:
  - `test_new_file_uploaded_verified_recorded_then_deleted`
  - `test_upload_failure_keeps_local_file_and_manifest_unchanged`: after a re-run with the switch off, the file is added exactly once.
  - `test_same_content_is_duplicate_not_uploaded`
  - `test_same_path_new_content_is_update_keeping_added_at`
  - `test_vendor_rename_flagged_not_replaced`: both entries remain.
  - `test_manifest_conflict_aborts_and_keeps_file`
  - `test_unicode_names_round_trip` (the Review Focus 5 name)
  - `test_empty_dirs_removed_after_ingest`
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_ingest.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `ingest.py`.
- [ ] **Step 4:** Re-run. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(indexer): inbox ingest with verify-then-delete"`

### Task 4: Remove command core

**Files:**
- Create: `indexer/src/ebook_indexer/remove.py`
- Test: `indexer/tests/test_remove.py`

**Interfaces:**
- Produces: `remove_items(s3, bucket: str, manifest: Manifest, target: str) -> list[str]`. `target` is a `rel_path`, or an id, which removes all of that id's files. It calls `delete_object(Bucket, Key)` without a `VersionId`, drops the entries, saves the manifest, and returns the removed rel_paths. It raises `KeyError` when nothing matches. It refuses keys outside `books/` and `models/` with `ValueError`.

- [ ] **Step 1: Write failing tests**:
  - `test_remove_by_id_removes_all_formats`
  - `test_remove_never_passes_version_id`: the fake asserts that `VersionId` is not in the kwargs.
  - `test_unknown_target_raises`
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(indexer): remove items by id or path"`

### Task 5: CLI, config and publish-new.sh rewired to the manifest

**Files:**
- Modify: `indexer/src/ebook_indexer/cli.py`, `indexer/src/ebook_indexer/config.py`, `indexer/src/ebook_indexer/publish.py` (delete `sync_books`, `find_orphan_books`, `delete_book_objects`), `scripts/publish-new.sh`, `config.example.yaml`
- Delete: `indexer/tests/test_prune.py`, and the `sync_books` tests in `test_publish.py`
- Test: `indexer/tests/test_cli.py`

**Interfaces:**
- Consumes: Tasks 1–4
- Produces:
  - Config: `inbox_root: Path | None`. `library_root` becomes optional and is used only by `migrate`/`verify-migration`.
  - Commands, all taking `--config`:
    - `ingest`: loads the manifest, runs `ingest_inbox`, and prints the report. Exits 1 if anything failed.
    - `index`: loads the manifest and builds from `records_from_manifest`, loading covers from S3. On `ManifestMissing`, or a manifest with zero entries, it prints `refusing to index: manifest missing or empty in <bucket>` and exits 2 without writing `out/`.
    - `publish`: `publish_site` + invalidation only.
    - `remove <target>`.
    - `grouping-report` (from the manifest).
  - `prune` is removed.

`publish-new.sh` order: ingest → index → publish → notify → backup. It counts new books from `added.json` as now. A failed ingest stops the script before `index`. Updates count as new only if their id is new, because `added.json` is keyed by id, so this falls out naturally.

- [ ] **Step 1: Write failing tests** in `test_cli.py` (patch `boto3.client` to return fakes):
  - `test_index_refuses_missing_manifest_and_writes_nothing` (Review Focus 1)
  - `test_index_refuses_empty_manifest`
  - `test_index_builds_from_manifest_without_library_root`
  - `test_prune_command_gone`: argparse rejects `prune`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Update `config.example.yaml` with `inbox_root: /path/to/lit-inbox`.
- [ ] **Step 4:** Run `.venv/bin/python -m pytest -q`, then `bash -n scripts/publish-new.sh`. Expected: PASS, and no syntax errors.
- [ ] **Step 5:** Commit: `git commit -am "feat: index and publish from the S3 manifest; retire prune"`

### Task 6: Migration and parity

**Files:**
- Create: `indexer/src/ebook_indexer/migrate.py`
- Modify: `indexer/src/ebook_indexer/cli.py` (commands `migrate`, `verify-migration`)
- Test: `indexer/tests/test_migrate.py`

**Interfaces:**
- Consumes: Tasks 1–2, `HashCache`
- Produces:
  - `expected_etag(path: Path, part_size: int = 8 * 1024 * 1024) -> str` reproduces S3's ETag for a boto3 upload with default `TransferConfig`: the hex md5 below the threshold, otherwise the md5 of the concatenated part md5s plus `-<n>`.
  - `@dataclass ParityReport`: `matched: int, uploaded: list[str], mismatched_reuploaded: list[str], extra_in_s3: list[str]`
  - `migrate(root: Path, s3, bucket: str, hash_cache: HashCache, today: str, apply: bool) -> ParityReport` runs in four steps:
    1. Build entries from `records_from_disk(root, hash_cache, extract_all=True)`, keeping ids and `books/<rel_path>` keys, `added_at` from `metadata/added.json`, and `kind="book"`.
    2. List `books/` once and compare sizes and ETags to the expected values. When `apply` is set, upload missing or mismatched files with the Task 3 ExtraArgs.
    3. Put the cover thumbnails.
    4. Save the manifest with `IfNoneMatch="*"`, so it refuses to overwrite an existing manifest.
  - With `apply=False`, it only reports.
  - `diff_catalogs(a: dict, b: dict) -> list[str]` compares two `catalog.json` dicts, ignoring `generatedAt` and `coverUrl` values but not cover presence, and returns human-readable differences.
  - CLI `verify-migration` builds the catalogue twice, from disk and from the manifest, prints the `diff_catalogs` output, and exits 1 if there are any differences.

- [ ] **Step 1: Write failing tests**:
  - `test_expected_etag_single_part`: compare against `hashlib.md5`.
  - `test_expected_etag_multipart_matches_known_value`: a 20 MiB file of `b"\0"`, with the expected value computed in-test from three part md5s, giving `-3`.
  - `test_dry_run_uploads_nothing`
  - `test_missing_and_mismatched_files_uploaded_when_apply`
  - `test_extra_s3_keys_reported_not_deleted`
  - `test_refuses_existing_manifest`
  - `test_diff_catalogs_empty_for_identical_builds_and_reports_title_change`
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(indexer): one-off migration with ETag parity and catalogue diff"`

### Task 7: Restore to a point in time

**Files:**
- Create: `indexer/src/ebook_indexer/restore.py`
- Modify: `indexer/src/ebook_indexer/cli.py` (command `restore --to <ISO-8601> [--apply]`)
- Test: `indexer/tests/test_restore.py`

**Interfaces:**
- Produces:
  - `@dataclass RestoreAction`: `key: str, action: Literal["copy-forward", "delete-marker"], version_id: str | None`
  - `plan_restore(versions: list[dict], markers: list[dict], at: datetime) -> list[RestoreAction]` is a pure function over `list_object_versions` pages. For each key, the target is the newest version or marker with `LastModified <= at`.
    - Target is a version that isn't current: `copy-forward`.
    - Target is a marker, or there is no target and the key exists now: `delete-marker`.
    - Already right: no action.
  - `apply_restore(s3, bucket: str, actions) -> int` uses `s3.copy({"Bucket", "Key", "VersionId"}, bucket, key)` (managed, so 5 GB+ works) and `delete_object` without `VersionId`.
  - CLI: covers prefixes `books/`, `models/`, `manifest/`. With no `--apply` it prints the plan. After applying, it tells Jay to run `publish-new.sh`.

- [ ] **Step 1: Write failing tests**:
  - `test_overwritten_key_copied_forward_to_version_at_t`
  - `test_key_deleted_after_t_restored`: delete marker newest, target an older version.
  - `test_key_created_after_t_gets_delete_marker`
  - `test_unchanged_key_no_action`
  - `test_apply_uses_managed_copy_for_large_objects`: the fake records `copy` calls, and `copy_object` is never called.
  - `test_apply_never_deletes_versions`
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(indexer): restore library to a point in time by copying versions forward"`

### Task 8: Object Lock retention extender (infra)

**Files:**
- Create: `infra/lambda/retention/extend.ts`, `infra/lambda/retention/index.ts`, `infra/lib/retention.ts`
- Modify: `infra/lib/ebook-share-stack.ts` (instantiate; `alerts.watch(retention.fn)`)
- Test: `infra/test/retention-extend.test.ts`, `infra/test/retention-construct.test.ts`

**Interfaces:**
- Produces:
  - `planExtensions(versions: {Key: string; VersionId: string; IsLatest: boolean; RetainUntil?: Date}[], now: Date): {Key: string; VersionId: string; RetainUntil: Date}[]` returns the latest versions whose `RetainUntil` is missing or earlier than now + 30 days, with `RetainUntil` set to now + 37 days.
  - The handler pages `ListObjectVersions` over books bucket prefixes `books/`, `models/` and `manifest/`, and over the whole backup bucket. For each latest version it calls `GetObjectRetention`, treating a missing retention as `undefined`, then calls `PutObjectRetention` (`Mode: "COMPLIANCE"`) for each planned item. It logs counts.
  - Construct `Retention({ buckets: s3.IBucket[] })`:
    - Node 22, a 15-minute timeout, and weekly `events.Rule`.
    - IAM limited to `s3:ListBucketVersions`, `s3:GetObjectRetention` and `s3:PutObjectRetention` on those buckets. It has no delete permissions.

- [ ] **Step 1: Write failing tests**:
  - `extends a latest version with no retention`
  - `skips a version already locked beyond 30 days`
  - `never extends non-latest versions`
  - `sets retain-until to exactly now+37d`
  - Construct test: `grants only list/get/put retention, has a weekly rule, and has no s3:Delete* action` (use `Template.fromStack` the way `backup-construct.test.ts` does).
- [ ] **Step 2:** `cd infra && npx vitest run test/retention-extend.test.ts test/retention-construct.test.ts`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `npx vitest run`. Expected: all pass, and `test/stack.test.ts` still passes.
- [ ] **Step 5:** Commit: `git commit -m "feat(infra): weekly Object Lock retention extender"`

### Task 9: Publish-only IAM user (infra) and credential helper

**Files:**
- Create: `infra/lib/publisher.ts`, `scripts/aws-publisher-credentials.sh`
- Modify: `infra/lib/ebook-share-stack.ts` (instantiate; `CfnOutput` `PublisherUserName`)
- Test: `infra/test/publisher.test.ts`

**Interfaces:**
- Produces:
  - Construct `Publisher({ booksBucket, siteBucket, backupBucket, distributionId: string, notifyFnArn: string, tableArns: string[] })` creates IAM user `lit-publisher` with no access key (Jay creates the key in the console). It has:
    - **Allow:** S3 Get/Put/ListBucket/`DeleteObject` on the books bucket (`books/*`, `models/*`, `manifest/*`). `GetObjectVersion` and `ListBucketVersions` on the books bucket, for restore. Put/Get/ListBucket on the site and backup buckets. `cloudfront:CreateInvalidation` on the distribution. `lambda:InvokeFunction` on the notifications function. `dynamodb:Scan` on the two tables.
    - **Explicit Deny:** the Global Constraints list, on `*`.
  - `scripts/aws-publisher-credentials.sh` is an AWS CLI `credential_process` helper. It runs `pass show aws/lit-publisher`, which holds two lines (access key id, then secret), and prints the `credential_process` JSON (`Version: 1`). It never echoes anything else and never writes a file.

- [ ] **Step 1: Write failing tests** in `publisher.test.ts`:
  - `denies DeleteObjectVersion and bucket configuration changes`: assert the Deny statement contains every action in the Global Constraints list.
  - `has no access key resource`
  - `allows DeleteObject only on the books, models and manifest prefixes`
  - `allows invalidation only on the configured distribution`
- [ ] **Step 2:** Run `npx vitest run test/publisher.test.ts`. Expected: FAIL.
- [ ] **Step 3:** Implement. For the helper, use `set -euo pipefail` and `pass show` into a variable, then `printf` the JSON with no `set -x`.
- [ ] **Step 4:** Run `npx vitest run` and `bash -n scripts/aws-publisher-credentials.sh`. Expected: PASS.
- [ ] **Step 5:** Commit: `git commit -m "feat(infra): publish-only IAM user and pass-backed credential helper"`

### Task 10: Runbook and README

**Files:**
- Create: `docs/operations/s3-master-runbook.md`
- Modify: `README.md` (architecture: manifest + inbox; "Removing a book" → `remove`; protection and restore section; residual risk: whole-account loss, mitigated by root MFA + re-download from sources)

The runbook has these sections, as numbered steps with the exact commands and a verification for each. Jay owns everything except the commands Claude runs, which are marked.
1. **Deploy** (Jay): `cdk deploy`, with the retention and publisher constructs.
2. **Enable Object Lock** on the books and backup buckets (Jay, admin): `aws s3api put-object-lock-configuration --bucket <b> --object-lock-configuration '{"ObjectLockEnabled":"Enabled","Rule":{"DefaultRetention":{"Mode":"COMPLIANCE","Days":30}}}'`. Verify with `get-object-lock-configuration`.
   - The runbook explains why this is done by CLI rather than in CDK: changing `ObjectLockEnabled` in CloudFormation risks a bucket replacement, and these buckets are `RETAIN`.
   - Once enabled, Object Lock can't be turned off.
3. **Create the publisher's access key** in the console, then store it with `pass insert -m aws/lit-publisher`, and add the `[profile lit-publisher]` with `credential_process` to `~/.aws/config`. Verify: `AWS_PROFILE=lit-publisher aws sts get-caller-identity` shows `user/lit-publisher`, and `aws s3api delete-object --version-id ...` is denied.
4. **Admin behind MFA**. Write both variants:
   - Authenticator app: create role `lit-admin` with trust condition `aws:MultiFactorAuthPresent`, then `aws sts assume-role --serial-number ... --token-code ...`.
   - Hardware key: deploy from the console or IAM Identity Center.
   Only then delete the `funandgames` access keys.
5. **Root checks**: confirm root MFA is enabled and there are no root access keys (IAM credential report). Report the result to Jay.
6. **Migration** (Claude runs; the deletion step needs Jay's OK):
   - `migrate` (dry run) → `migrate --apply` → `verify-migration` (must print no differences) → `index` + `publish` from the manifest.
   - A real restore drill: overwrite one test object, run `restore --to <before>`, apply, and confirm the sha256 matches.
   - Then, **only with Jay's explicit OK**, delete the bundle folders under `~/projects/ebooks`, keeping `.claude/` and `.playwright-mcp/`.
7. **Day-to-day**: drop files into the inbox and run `publish-new.sh`. Use `remove <id>` and `restore --to`.

- [ ] **Step 1:** Write both documents.
- [ ] **Step 2:** Check every command and flag in the runbook against Tasks 5–9 (`--apply`, `--to`, profile name, pass path).
- [ ] **Step 3:** Commit: `git commit -m "docs: runbook and README for the S3-master library"`
