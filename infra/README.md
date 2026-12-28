# ebook-share infra

CDK app (TypeScript) for the ebook-share stack: S3 storage, CloudFront site,
Cognito auth (Google sign-in, restricted to an allowlist), and an HTTP API for signed
download URLs.

## Deploy

```
npm run deploy
```

Then, from the repo root, apply the stack outputs to the site config:

```
python3 scripts/apply-outputs.py
```

## Google OAuth secret

The Google identity provider reads its client credentials from Secrets
Manager, at the secret name in `googleOAuthSecretName` in
`infra/config.local.json` (`ebook-share/google-oauth`). The secret must be a
JSON object with these fields:

```json
{
  "client_id": "...",
  "client_secret": "..."
}
```

## Authorizing an account

Access is controlled by a comma-separated allowlist of emails in an SSM
parameter (`/ebook-share/allowed-emails`). To add someone:

```
aws ssm put-parameter --region us-east-1 \
  --name /ebook-share/allowed-emails \
  --type String --overwrite \
  --value "a@x,b@y"
```

This takes effect within about 60 seconds (the pre-signup Lambda caches the
parameter for that long) and requires no redeploy. A newly authorized account still needs
to sign in with Google once to create their Cognito user.

**SSM-parameter-freeze caveat:** the `AllowedEmails` parameter in
`lib/auth.ts` is seeded by CDK on first deploy only so there's an allowlist
before anyone has run the CLI command above. After that first deploy, do
**not** change that resource's properties (name, description, or seed
value) in code — any change makes CloudFormation reset `Value` on the next
deploy, silently evicting every account added via `put-parameter`. Manage
the allowlist only through the AWS CLI, never by editing the CDK source.

## Removing an account

Removing an email from the allowlist parameter only blocks *new* sign-ups —
the pre-signup trigger fires once, at account creation, so an existing
Cognito user keeps working. To fully revoke someone:

1. List users to find their username:
   `aws cognito-idp list-users --user-pool-id <user-pool-id>`
2. Delete their account:
   `aws cognito-idp admin-delete-user --user-pool-id <user-pool-id> --username <username>`

Their refresh tokens die with the user, so any cached session stops working
once it needs to renew.

## Admins (category management)

Members of the Cognito group `admins` can accept category suggestions and add
categories directly. Add someone who has already signed in with
`scripts/make-admin.sh <email>`; remove them with
`aws cognito-idp admin-remove-user-from-group --user-pool-id <pool> --username <username> --group-name admins`.
Group membership is read from the ID token, so changes take effect at the next
sign-in (or token refresh, at most an hour).

Category state lives in the `Library/Table` DynamoDB table (retained). The seven
built-in categories are seeded by custom resources on deploy; they are never
deleted or renamed by CDK. `scripts/pull-edits.py` copies edits into
`metadata/overrides.yaml`; `scripts/backup.sh` exports the table.

## Notifications

`Notifications/Table` is disposable: rows carry a 90-day TTL, the table is not
retained on stack deletion and `scripts/backup.sh` does not export it. The
notifications Lambda has `cognito-idp:ListUsers` / `ListUsersInGroup` on the pool
(recipient fan-out) and read access to the library table (suggestion status). The
library Lambda has the same Cognito permissions plus write access to the
notifications table. `scripts/publish-new.sh` invokes the notifications Lambda
directly (`NotificationsFunctionName` output) after a publish that added books;
that needs `lambda:InvokeFunction` on the caller's credentials.

## Send to Kindle (SES)

The stack verifies the site domain in SES with Easy DKIM (three CNAMEs in the hosted
zone) and sends from `kindleSender` (`config.local.json`).

Each reader saves up to five devices under `/settings`, one per Amazon
`@kindle.com` address, and marks one the default. The address that was saved
before devices existed is migrated on first read and shows up asking to be named.

One-time steps:

1. **Sandbox testing.** New SES accounts are sandboxed: mail goes only to verified
   addresses. SES console → Identities → Create identity → *Email address* → your own
   `@kindle.com` address; click the confirmation link Amazon emails (it lands in your
   Kindle library as a document — open it there). Add the sender to your Amazon
   approved personal-document senders. Then `/settings` → save the address → send a
   small EPUB.
2. **Production access.** SES → Account dashboard → *Request production access*:
   transactional mail, personal library, tens of messages a month. Until approved,
   other users see "Kindle delivery isn't enabled for everyone yet".

Bounces, complaints, and rejects reach the `kindle-events` Lambda, which notifies the
user, logs `kindle.bounce`, and emails the alerts topic.

## Reviewing events

Every Lambda writes one JSON line per business event with an `event` field. In
CloudWatch Logs Insights, select the Lambda log groups and run:

    filter ispresent(event) | sort @timestamp desc | limit 200

or narrow to `filter event like /^kindle\./`. Events: `download.issued`,
`suggestion.created|accepted|rejected`, `category.created`, `notification.fanout`,
`kindle.sent`, `kindle.oversize`, `kindle.send_failed`, `kindle.bounce`. The `kindle.sent`,
`kindle.send_failed`, and `kindle.bounce` events carry a `deviceId` field identifying which
device was targeted or rejected the send. Kindle Lambdas keep logs 3 months; the others 1 month.

## Alerts

`Alerts/*` creates one SNS topic (email subscription from `alarmEmail` in
`config.local.json`) and ten CloudWatch alarms: `Errors ≥ 1` in 5 minutes for each of
the eight Lambdas, `5xx ≥ 1` in 5 minutes on the HTTP API, and month-to-date
`EstimatedCharges > $5` (USD, 6-hour period). Every alarm emails on ALARM and again on
OK, and treats missing data as fine (a quiet site is not a broken site).

Two one-time steps after the first deploy that creates the topic:

1. **Confirm the subscription.** SNS emails "AWS Notification - Subscription
   Confirmation" to `alarmEmail`; click the link, or nothing is ever delivered.
2. **Enable billing alerts.** The `AWS/Billing` metric is only published (and only in
   `us-east-1`) after you turn on *Receive Billing Alerts*: console → Billing and Cost
   Management → Billing preferences → Alert preferences. Until then the charges alarm
   simply stays in `INSUFFICIENT_DATA`.

To change the address, edit `alarmEmail` and redeploy; the old subscription is removed
and the new one needs confirming.

## Construct IDs that must never be renamed after first deploy

These constructs use `RemovalPolicy.RETAIN` and are keyed by their CDK
logical id, which is derived from the construct id path. Renaming any of
them causes CloudFormation to create a brand-new resource and orphan (not
delete, but stop managing) the old one:

- `Storage/Books` — the books S3 bucket
- `Storage/Backup` — the backup S3 bucket
- `Api/Downloads` — the downloads DynamoDB table
- `Auth/UserPool` — the Cognito user pool
- `Library/Table` — the category overlay table
- `Backup` — the weekly export construct
- `Backup/Fn` — the weekly export Lambda
- `Backup/Weekly` — the EventBridge rule that triggers it

## Sending the right token to `/download`

The SPA must send the Cognito **ID token** — not the access token — as the
`Authorization` header on `POST /api/download`. The download Lambda reads the
signed-in user's email from the token's `email` claim, which only the ID
token carries; requests authenticated with an access token are rejected
with 401 (no email claim).

## Adding books

Drop new bundle folders into the inbox (`inbox_root` in `config.yaml`), then run
`AWS_PROFILE=lit-publisher scripts/publish-new.sh` from the repo root: it ingests the inbox into
S3, indexes from the manifest and publishes the updated catalog in one step, printing how many
books were newly added and confirming the CloudFront invalidation for `catalog.json`. See
`docs/operations/s3-master-runbook.md`.

## Enrichment preview

Preview what Open Library / Google Books enrichment would fill in before running `index` for
real:

```bash
GOOGLE_BOOKS_API_KEY=$(cat ~/.config/ebook-share/google-books-api-key) \
  scripts/preview-enrichment.py --config config.yaml --limit 40
```

It builds the catalogue in memory with enrichment enabled — never writing `added.json`,
`covers/`, `out/`, or touching AWS — and diffs each book against the currently published
`out/catalog.json` (in the main checkout by default; pass `--catalog` for a different one).
It writes `enrichment-preview.md` (gitignored) next to `--config`, grouped by field (title,
authors, year, publisher, subjects, description) with old value vs new, plus a list of books
not yet in the published catalog. `--offline` runs cache-only, with no network calls at all —
useful for a quick pass, or once the cache is already warm. `--limit N` caps how many books are
built, for a fast look at a small batch. The Google Books key is read only from
`GOOGLE_BOOKS_API_KEY` in the environment; never put it in a file.

## Works and editions

A card is now a **work**, not a copy: every edition of a title by the same author shares one
card with an edition picker, however many bundles it arrived in. Grouping runs in the indexer
and is automatic and conservative:

- Two copies are the **same edition** when a file is byte-identical, they share an ISBN, or
  they're one bundle's formats of the same title.
- Two editions are the **same work** when the title matches ignoring edition markers ("Second
  Edition", "2nd ed.", and the like) and they share at least one author. Subtitles are never
  stripped — stripping them would have merged six different Dune novels into one card.
- A copy with no authors only joins a work through the file or ISBN rules above.

Every catalog entry keeps its existing `id` and gains `editionId`/`workId`; an edition's
canonical entry also carries `workLinks`, the other editions the title-and-author rule links it to
(ignoring corrections). Nothing that reads ids by id — reading statuses, download history, category
edits — needs a migration.

**Grouping report.** Preview how the library would group before publishing:

```bash
cd indexer && .venv/bin/python -m ebook_indexer grouping-report --config ../config.yaml
```

It's read-only apart from `metadata/hashes.json` (see below). It writes `out/grouping-report.md`,
listing every card that groups more than one copy (with the rule that linked each one), every
category that would settle to a value some copy didn't have, and every same-title pair the rules
keep apart, with why.

**Hash cache.** The first publish after this change hashes the whole library once, into
`metadata/hashes.json` (gitignored, like `publish-state.json`). Later publishes hash only files
that are new or have changed size or modification time. The cache is checkpointed every 200 newly
hashed files and saved even if a run fails or is interrupted, so an interrupted first run picks up
where it stopped; `index --limit` never drops cache entries.

**Admin corrections.** Signed-in admins can merge, split and reset cards from the book dialog —
this is the only supported way to correct a grouping; don't hand-edit `overrides.yaml`. Corrections
are stored as `WORKEDIT` rows in the library table and apply live on the site immediately: the site
groups the catalog's `workLinks` and the correction rows with the same union-find the indexer runs, so
its cards, card ids included, are the cards the next publish would produce. Corrections reach
`overrides.yaml`, and the published catalog, only when you run `scripts/pull-edits.py` and then
publish. `pull-edits.py` folds each row into a `work:` key in `overrides.yaml` and removes a `work:`
key once its correction row is gone; it still preserves comments and entry order when it writes. Until
then they live only in DynamoDB: the site applies them once its overlay loads, but the catalog, and
anything reading it without the overlay, does not carry them.

**Wrong ISBNs.** Publishers occasionally stamp two different books with the same ISBN, which makes
them one edition — a merge the app can't undo, because split works on editions. Correct it in
`overrides.yaml` with an `isbn:` key on the affected book (`isbn: null` drops the ISBN); the indexer
uses the override both for grouping and for the enrichment lookup. The grouping report's "isbn"
links are where these show up.

A managed edition stops attracting newly published books that only match it through title and
author — it still joins an identical file or shared ISBN, but the title-and-author rule leaves it
alone. Reset the card to make it automatic again. Merging manages every edition of the card that
moved. Splitting manages the split-off edition and every other edition of the remainder except the
remainder itself, which stays automatic unless it already had a row — so a split card still takes
in a newly published matching edition, instead of being frozen until Reset.

Corrections are made through `PUT /api/works/edits` and `POST /api/works/edits/reset`, both
admin-only.

**Orphan corrections.** A row whose edition has since left the library (the book was deleted, or
`remove` deleted it) can't be reached by Reset — there's no card left to open it from — and
`pull-edits.py` reports it as `orphan: <id>` on every run until it's gone. The sidebar shows an
admin-only "Orphan corrections" panel listing these by their (now meaningless) edition id, each with
a button that deletes just that row through `POST /api/works/edits/reset`, the same endpoint Reset
uses; it accepts any row key regardless of whether the edition still exists.

**Known limitation.** A work's `workId` is its earliest-added copy's id. Deleting that copy (for
example with `remove`) moves the `workId` to the next-earliest copy, and any state stored
against the old id — reading status, category, downloads — stops attaching. This is documented,
not engineered around; deleting books is rare.

## Deploying the web app

`scripts/deploy-web.sh` builds `web/` and syncs it to the site bucket (it never touches
`catalog.json` or `covers/`, which the indexer owns). `scripts/deploy-web.sh --dry-run`
shows what would change. Run it after any front-end change. For local development,
`cd web && npm run dev` serves http://localhost:5173 against the live catalog and API
(that origin is registered on the Cognito client). `scripts/write-web-env.py` writes
`VITE_DEV_PROXY_TARGET` into the web env files so the dev server can proxy
`/api`, `/catalog.json`, and `/covers` to the deployed CloudFront distribution
without needing CORS.

## Session cookies (catalog access)

`/catalog.json` and `/covers/*` are gated behind CloudFront signed cookies,
not the Cognito JWT directly. After sign-in, the SPA calls `GET /api/session`
(with the Cognito ID token in the `Authorization` header); the session Lambda
signs a CloudFront custom policy with the private half of the configured
signing key and returns it as three `HttpOnly`, `Secure`, `SameSite=Lax`
cookies (`CloudFront-Policy`, `CloudFront-Signature`, `CloudFront-Key-Pair-Id`)
scoped to the whole site, valid for 2 hours. While signed in, the app calls
`GET /api/session` again every 90 minutes to renew the cookies silently, so a
tab left open keeps working. `DELETE /api/session` is unauthenticated (it
only clears cookies, via `Max-Age=0`) so sign-out can end the session even
when the Cognito ID token has already expired and there's no refresh token
left to renew it; short of that, the cookies simply expire on their own.
Because renewal depends on a live ID token, removing someone from Cognito
(see "Removing an account" above) ends their catalog access within at most
2 hours, once their current cookie expires.

**Rotating the signing key:** run `scripts/make-signing-key.sh --rotate`, then
`npm run deploy`. The CloudFront `PublicKey` resource's name is derived from a
hash of the PEM (see `lib/signing.ts`), so a new key produces a new resource
name — CloudFormation creates the new `PublicKey` and deletes the old one
instead of attempting an in-place key-material update, which CloudFront
rejects. Existing signed cookies stop validating as soon as the deploy
completes (their signature was made with the old, now-deleted key); anyone
with an active session simply needs to reload and sign in again.

## Configuration

Deployment configuration lives in `infra/config.local.json` (gitignored, one
per environment) — copy `infra/config.example.json` and fill it in. Every key
in `InfraConfig` (`lib/config.ts`) is required; `loadConfig` also refuses to
proceed if `cloudfrontPublicKeyPem` still matches the example config's
placeholder key, since that key's private half is public and deploying with
it would let anyone forge a valid session. Run `scripts/make-signing-key.sh`
first to generate a real key pair (private key → Secrets Manager, public key
→ `config.local.json`).

## Backups

Backups live in their own versioned S3 bucket (the `Storage/Backup` bucket,
`RemovalPolicy.RETAIN`) — not in a prefix inside the books bucket. Keeping
them out of the bucket they protect means a bad sync or a recursive delete
against the books bucket can't take the backups down with it. There are
three layers:

**1. Point-in-time recovery (PITR) on both DynamoDB tables.** The library
table and the downloads table each have continuous PITR enabled, covering
any point in the last 35 days to the second. This is the primary restore
path for table data — see "Restoring a table" below. The JSON exports
described in layers 2 and 3 are a readable secondary artifact, not the
primary path: they're plain `aws dynamodb scan --output json` snapshots,
useful for auditing past rows by eye, not for re-importing into a table.

**2. `metadata/` backed up at the end of every publish.** `scripts/publish-new.sh`
runs `scripts/backup.sh` as its last step, so every publish leaves a fresh
copy behind. It can also be run by hand:

```
scripts/backup.sh
```

`scripts/backup.sh --dry-run` shows what would be uploaded without writing
anything. It syncs the current `metadata/` contents (which a later run can
overwrite) to `metadata/` in the backup bucket, writes a
`metadata-<stamp>.tar.gz` snapshot of the whole `metadata/` directory (minus
`publish.log`) to `metadata-archives/` so a bad enrichment run or an
accidental edit can be rolled back to any prior backup, not just the most
recent one, and copies `infra/outputs.json`, `infra/config.local.json`, and
`config.yaml`. It also exports both DynamoDB tables to
`dynamodb/library-<stamp>.json` and `dynamodb/downloads-<stamp>.json`, in the
same format as layer 3 below.

**3. A weekly Lambda (`Backup/Fn`) exporting both tables.** Triggered by the
`Backup/Weekly` EventBridge rule on a 7-day rate, independent of whether
anyone has published recently, so the JSON exports don't go stale between
publishes. It writes to the same `dynamodb/<table>-<stamp>.json` keys as
`scripts/backup.sh`, and its failures page through the same Errors alarm as
the other Lambdas (see "Alerts").

The backup bucket is private and the download Lambda can only presign keys
listed in the catalog, so none of this is reachable from the site.

### Restoring a table

A PITR restore **creates a new table** — it does not restore in place. After
restoring, every Lambda whose `LIBRARY_TABLE` or `DOWNLOADS_TABLE`
environment variable pointed at the old table needs to be repointed at the
new one (`notifications.fn`, `api.downloadFn`, `backup.fn`, `kindle.fn`,
`kindle.eventsFn`, and the `library` and `api` Lambdas that own the tables).
It's easy to forget this step under pressure and end up with some Lambdas
reading the restored table and others still reading the old one.

```
aws dynamodb restore-table-to-point-in-time --source-table-name <table> \
  --target-table-name <table>-restored --use-latest-restorable-time
aws dynamodb wait table-exists --table-name <table>-restored
```

This was rehearsed against the library table on 2026-09-13: a restore-to-latest
of `EbookShare-LibraryTableDD80DB24-1ATPWWZ91C7NF` into
`EbookShare-LibraryTableDD80DB24-1ATPWWZ91C7NF-drill` came back with 106 items,
matching the live table's 106, confirming PITR restores the full row count.
The drill table was then deleted (`aws dynamodb delete-table`) so it wouldn't
sit around as a second billed table.

### Restoring `metadata/` and config files

```
aws s3 sync s3://<backup-bucket>/metadata/ metadata/
aws s3 cp s3://<backup-bucket>/infra/outputs.json infra/outputs.json
aws s3 cp s3://<backup-bucket>/config.yaml config.yaml
aws s3 cp s3://<backup-bucket>/infra/config.local.json infra/config.local.json
```

To restore `metadata/` from a specific point in time instead of the latest
sync:

```
aws s3 cp s3://<backup-bucket>/metadata-archives/metadata-<stamp>.tar.gz .
tar -xzf metadata-<stamp>.tar.gz
```

### Books bucket versioning

The books bucket itself is versioned, so a deleted book is recoverable from
its noncurrent version for 30 days (after which the lifecycle rule expires
it). Versioning on an S3 bucket cannot be turned off once enabled — only
suspended, which stops new versions from being created but leaves existing
ones in place.
