# S3 as the library's only home — design

Status: for Jay's approval (builder-checked) · 2026-12-26 · Project 1 of 2 (project 2: 3D models, see
`2026-12-26-3d-models-design.md`, which is rebased onto this once approved)

## Intent

Today Lit is a mirror of `~/projects/ebooks` (216 GB): the catalogue is rebuilt from a fresh
scan of the local disk on every publish, and deleting a local file removes the book. Jay does
not want to keep the library on his PC; local disk should only be used while something is
being added. S3 becomes the master copy of every file; the PC is a temporary workspace.

The same change makes room for 3D model sets (project 2), which are larger and which Jay never
wants stored locally.

## Goals

- Every file Lit serves lives in S3 and nowhere else needs to. After migration,
  `~/projects/ebooks` can be deleted without the site or future publishes noticing.
- Adding stays one step: drop downloaded files in an inbox folder, run `publish-new.sh`. Files
  are uploaded, verified and then removed from the inbox automatically.
- Removing or renaming an item is a deliberate command, never a side effect of a missing file.
- Everything the site shows (titles, covers, editions, categories, overrides, notifications)
  works exactly as today.
- Deliberate or accidental destruction in S3 is recoverable (see Protection).

## Non-goals

- Changing anything readers see on the site.
- A web upload UI. Adding stays a command on Jay's machine.
- Remote fetch from vendors (deferred; recorded in the models design).
- A second AWS account for backup (Jay declined; residual risk recorded below).

## Anti-goals

- Any code path that deletes or overwrites an S3 object because a local file is absent.
- Losing the ability to re-run enrichment, regrouping or override changes without
  downloading the library back from S3.
- Making routine publishing need administrator credentials.

## Constraints

- AWS account 989232581535, us-east-1. Books bucket `ebookshare-storagebooksde721c86-…`
  (versioned, noncurrent versions expire after 30 days, Intelligent-Tiering), site bucket
  (catalog + covers, rebuilt on publish), backup bucket (versioned, metadata + DynamoDB
  exports, same account).
- Today's indexer pipeline (`indexer/src/ebook_indexer/`): scan → extract (EPUB/PDF/archive
  metadata + cover) → hash (sha256 cache) → group (`book_id(bundle, normalize_name(file))`) →
  enrich (Open Library / Google Books, cached in `metadata/`) → categorize (`overrides.yaml`) →
  works/editions → catalog → publish (`sync_books`, `publish_site`, orphan `prune`).
  All of it except scan/extract/hash works on data, not files, and must keep working.
- IDs are permanent: they key overrides, edits in DynamoDB, download logs and notifications.
  An item's id stays `book_id(bundle, normalize_name(filename))` forever, even though the file
  is no longer on disk.
- The local AWS identity `funandgames` has `AdministratorAccess` with long-lived keys; deploys
  and IAM changes are Jay's to make (Claude's auto-mode blocks deploys).

## Approaches considered

- **A. Manifest file in S3 — chosen by Jay.** `library.json` in the books bucket, one entry per
  file, holding everything the pipeline used to get from the disk. Versioned and locked like
  the files, so "roll back to time T" covers the library's record too. Smallest indexer change.
- B. DynamoDB table of items. Better at concurrent writes, but a second kind of state outside
  Object Lock and the rollback story, and an indexer rewrite for no gain at one writer.
- C. Rebuild by scanning S3. Rejected: extraction needs the files, so every full rebuild would
  re-download the library (time and egress).

## Design

### The manifest

`s3://<books>/manifest/library.json` (path is the builder's call), one entry per *file*
(not per book; an EPUB and PDF of one book are two entries with the same id), containing:

- `id`, `bundle`, `rel_path` (as today, posix, relative to the old library root — this keeps
  every existing S3 key `books/<rel_path>` and every id unchanged), `format`, `size`, `sha256`,
  `s3_key`, `added_at`, `updated_at`
- the extracted metadata the pipeline used to read from the file: title, authors,
  description, subjects, isbn, publisher, year, archive kind, and the cover (stored as the
  cover image object in S3, referenced from the entry, not inlined)

The indexer gains a "manifest source" that produces the same in-memory records the scanner
and extractors produce today, so grouping, enrichment, overrides, works/editions and catalog
building run unchanged. Enrichment cache, `overrides.yaml` and `added.json` stay in
`metadata/` in the repo as today.

A write takes a lock (e.g. a conditional put of a lock object, or S3 conditional writes on
the manifest's ETag) so two runs can't clobber each other. Every write produces a new object
version, which is what makes rollback possible.

### Adding: the inbox

A configured inbox folder (e.g. `~/lit-inbox/`), laid out like the library today:
`<bundle>/<FMT>/<file>`. `publish-new.sh`:

1. scans the inbox, hashes and extracts each file (existing extractors);
2. uploads each file to `books/<rel_path>` (multipart for large files) and re-reads its
   checksum from S3 to verify;
3. writes its manifest entry; only after the manifest write succeeds,
4. deletes the local file;
5. builds and publishes the catalogue from the manifest, notifies, backs up — as today.

Updates and duplicates *[Claude's call]*: a file whose sha256 already exists in the manifest
is skipped as a duplicate and reported. A file whose `rel_path` already exists is an
**update**: same id, new version in S3,
`updated_at` set, not counted as "new" in notifications. A failure at any step leaves the
local file in place and the manifest untouched for that file, so re-running is safe.
A new file whose id already exists (e.g. a PDF arriving for a book that so far has only an
EPUB) joins that book, as grouping does today, and does not count as a new book. A file in an
existing bundle with the same format and a near-identical title to an existing entry (a
vendor rename) is added but flagged in the publish output as a likely replacement, so Jay can
`remove` the old one; nothing is replaced automatically.

The manifest is not books-only *[Claude's call]*: each entry has a `kind` (`book` now,
`model` in project 2) and the publishing policy and restore cover the `models/` prefix from
the start, so project 2 adds no new state or protection work.

### Removing and renaming

New indexer commands, e.g. `remove <id|rel_path>` and `rename <rel_path> <new rel_path>`.
Remove deletes the S3 object (a delete marker under versioning) and the manifest entry.
Rename is the dangerous one, because ids come from bundle + filename: it must keep the old id
(stored explicitly in the entry) rather than recompute it, or existing overrides, edits and
download history detach. The builder decides whether rename exists at all in v1; if it does,
id stability is a requirement.

The existing orphan `prune` is retired. Nothing compares S3 against a local scan any more.

### Migration (one-off)

1. Build the manifest from the current local library with the current pipeline (it already
   has every file's hash, metadata and cover), keeping every id and S3 key.
2. Verify parity: every manifest entry's S3 object exists with the same size and sha256
   (compute from S3 where no checksum is stored; this is the slow step, ~216 GB read inside AWS
   or streamed — builder's call on how), upload anything missing, and list any S3 object under
   `books/` not in the manifest for Jay to decide on.
3. Publish from the manifest and confirm the catalogue is identical to one built from the
   disk (same ids, titles, categories, editions, covers).
4. Only then, with Jay's explicit OK in the conversation, delete the library's bundle
   folders in `~/projects/ebooks`. The folder itself stays: it also holds
   `.claude/settings.local.json`, `.playwright-mcp/`, and it is the working directory that keys
   Claude's memory for this project. *[Claude's call, from the builder check]*

### Protection

1. **Least-privilege publishing credentials.** *Jay chose:* routine publishing runs as a
   dedicated publish-only IAM user whose access keys live in the `pass` store, so publishing
   stays unattended (Claude keeps running `publish-new.sh` under Jay's existing allow rule).
   That identity can
   upload objects, read, add delete markers, write the manifest/site/backup objects and
   invalidate CloudFront, and **cannot** `s3:DeleteObjectVersion`, change bucket versioning,
   lifecycle, Object Lock or policy, or delete buckets. Administrator access moves behind MFA
   (assume-role with an MFA condition) and is used for deploys only; the long-lived admin keys
   on this machine are removed. Jay's MFA device type is not yet known: with an authenticator
   app the CLI assume-role works; with a hardware key, deploys go through the console or IAM
   Identity Center instead. The builder writes both procedures and asks Jay which applies when
   the IAM step comes up. The policy covers everything `publish-new.sh` does: S3 (books,
   models, manifest, site, backup), the CloudFront invalidation, the notifications Lambda
   invoke and the DynamoDB scans in `backup.sh`; the extender Lambda alone gets
   `s3:PutObjectRetention`. Jay makes the IAM changes; the builder writes the policy and the
   steps.
2. **S3 Object Lock, compliance mode**, on the books bucket and the backup bucket (enable on
   the existing buckets; versioning is already on). Note: default retention runs from when a
   version was *written*, so on its own it protects a file only for its first 30 days.
   **Jay chose to add a scheduled retention extender**: a weekly scheduled Lambda extends every *current* version's retention to now + 37 days, so
   no current file can be permanently destroyed by anyone, including root, while a removed or
   replaced file's old version becomes deletable 37 days after it stopped being current.
   Removed or replaced files are billed for up to that long.
3. **Rollback script**: `restore --to <time>` restores, for every key under `books/`,
   `models/` and the manifest, the version current at that time by copying that version
   forward as the new current version (never by deleting delete markers or versions, so it
   runs on the publishing credentials), then republishes. Dry-run by default, listing what would change.

Restore procedures recorded in the README:
- *Mistake or tampering inside the account:* rotate credentials first, then `restore --to T`.
- *Whole account lost (root compromise, closure):* the residual risk Jay accepted by declining a
  second account. Mitigations: root MFA (hardware key) and no root access keys — the builder
  checks and reports both; last resort is re-downloading from the original sources (Humble
  etc.), using `metadata/` from the repo to rebuild ids and overrides.
- *Drill:* the rollback script gets an offline test, and one real restore of a single file is
  run during migration to prove it.

## Left to the builder

- Manifest path, schema details and lock mechanism.
- Inbox location and whether `publish-new.sh` keeps its name and shape.
- How the parity check reads 216 GB (S3 additional checksums, a Lambda, or streaming).
- Whether `rename` ships in v1.
- Tests in the existing offline style.
