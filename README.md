# Lit Library

[![CI](https://github.com/DavidJDrake/lit-library/actions/workflows/ci.yml/badge.svg)](https://github.com/DavidJDrake/lit-library/actions/workflows/ci.yml)

A private, personal ebook library on AWS: sign in with Google, browse ~1,300 books
with covers, search and filter them in the browser, and download any title
through a short-lived link. The whole thing runs for well under **$1/month** —
no servers, no database to babysit, and nothing on the home machine needs to
be online for the site to work.

> **Built with Claude Code.** This project was developed end-to-end with
> [Claude Code](https://claude.com/claude-code) — see [How it was built](#how-it-was-built).

## What it does

- **Google sign-in, allowlist-gated.** Amazon Cognito federates to Google; a
  pre-signup Lambda rejects any account not on an allowlist kept in SSM
  Parameter Store (editable without a redeploy). Native Cognito sign-up is
  disabled at both the client and the trigger, so the only door is Google.
- **Everything is gated, not just the files.** The catalog and cover images
  are served by CloudFront only with a signed cookie that the site issues
  after sign-in (2 h, renewed silently while you're signed in, `HttpOnly`);
  a CloudFront Function blocks
  percent-encoded and dotted-path attempts to route around the gate.
  Book downloads are 15-minute presigned S3 URLs minted by a JWT-protected
  API and logged to DynamoDB.
- **Instant search.** The catalog (`catalog.json`, ~1 MB) loads once; fuzzy,
  word-order-independent search and faceted filters (category, format,
  publisher, bundle, author, year) run entirely client-side.
- **Shared, editable categories.** Anyone signed in can move a book to another
  category or suggest a new one; members of a Cognito `admins` group accept
  suggestions or add categories directly. Edits live in a small DynamoDB
  table that the site merges over the static catalog, and
  `scripts/pull-edits.py` folds them back into `metadata/overrides.yaml`.
- **Notifications.** A bell in the header shows new suggestions (admins), the
  outcome of your own suggestions, new categories, and "N new books added"
  after each publish. Per-recipient rows in a small DynamoDB table with a
  90-day TTL; the site polls every five minutes.
- **Send to Kindle.** One click emails the EPUB (or PDF) to a saved `@kindle.com`
  address through Amazon SES, up to 28 MB. Save several devices, pick one per send,
  and a bounce turns into a notification naming the device that rejected it. Sends
  happen synchronously in one Lambda, which is right for a handful of readers — if
  volume ever grows, the upgrade path is an SQS queue and a worker Lambda.
- **Cheap storage.** ~73 GB of books sit in S3 Intelligent-Tiering, which
  drifts untouched titles down to ~$0.004/GB-month with no retrieval fees.
- **Metadata from the files themselves.** A Python indexer reads embedded
  EPUB/PDF metadata, groups EPUB+PDF pairs into one book, enriches titles
  via Open Library / Google Books (cached on disk), derives categories, and
  renders WebP cover thumbnails. Manual corrections go in an `overrides.yaml`.
- **One card per book.** Copies bought in several bundles, a book's EPUB and PDF, and different
  editions of a title share a card with an edition picker; admins can merge and split cards.

## Architecture

```mermaid
flowchart LR
  subgraph local["Home machine (occasional)"]
    IDX[indexer<br/>scan · extract · enrich · publish]
  end
  subgraph aws["AWS (us-east-1)"]
    CF[CloudFront<br/>custom domain + ACM]
    SITE[(S3 site bucket<br/>SPA · catalog.json · covers)]
    BOOKS[(S3 books bucket<br/>Intelligent-Tiering)]
    COG[Cognito<br/>Google IdP + allowlist trigger]
    API[HTTP API · JWT authorizer]
    DL[download Lambda]
    SESS[session Lambda]
    LIB[library Lambda]
    NOTIF[notifications Lambda]
    KIN[kindle Lambda]
    KEV[kindle-events Lambda]
    DDB[(DynamoDB<br/>downloads log)]
    LIBT[(DynamoDB<br/>categories + suggestions)]
    NOTIFT[(DynamoDB<br/>notifications, 90-day TTL)]
    SM[(Secrets Manager<br/>cookie-signing key)]
    SES[(SES)]
  end
  IDX -->|"ingest from inbox, manifest"| BOOKS
  IDX -->|catalog + covers| SITE
  CF -->|"/ (public)"| SITE
  CF -->|"/catalog.json, /covers/* (signed cookie)"| SITE
  CF -->|"/api/*"| API
  API --> DL --> DDB
  DL -->|presigned URL| BOOKS
  API --> SESS --> SM
  API --> LIB --> LIBT
  API --> NOTIF --> NOTIFT
  LIB --> NOTIFT
  API --> KIN --> SES
  KIN -->|log| DDB
  SES -.->|bounce| KEV --> NOTIFT
  IDX -.->|books added| NOTIF
  COG -.->|ID token| API
```

**Request flow:** visit the site → Google sign-in via the Cognito hosted UI
(PKCE code flow, hand-rolled, tokens in `sessionStorage`) → the SPA calls
`GET /api/session` to obtain CloudFront signed cookies → loads `catalog.json`
and covers → a download click calls `POST /api/download` with the ID token
and navigates a hidden iframe to the returned presigned URL.

## Repository layout

| Path | What |
|---|---|
| `indexer/` | Python CLI (`ebook_indexer`): scan → extract → group → enrich → categorize → catalog → publish. 81 tests, all offline. |
| `infra/` | AWS CDK (TypeScript): storage, CloudFront + signing key group, Cognito, HTTP API, six Lambdas. 240 tests (CDK assertions + Lambda units), all offline. |
| `web/` | React + Vite + TypeScript SPA. 222 tests (vitest + Testing Library), all offline. |
| `scripts/` | Glue: copy CDK outputs into config, write web env files, generate the signing key, deploy the web app, refresh the catalog (`publish-new.sh`), back up state (`backup.sh`), make an admin (`make-admin.sh`), pull category edits (`pull-edits.py`), notify readers of new books (`notify-books-added.py`, run by `publish-new.sh`). |
| `docs/superpowers/` | The design specs and the implementation plans that were actually executed (see below). |

## How it was built

This repository was produced with **Claude Code** (Claude Fable 5) and is
kept as an honest record of that process rather than a cleaned-up
afterthought:

- `docs/superpowers/specs/` holds the design specs that came out of
  brainstorming sessions — including the decisions that changed direction
  (the original "upload on request" design was dropped once the storage
  math showed the whole library costs ~$0.40/month to keep in S3).
- `docs/superpowers/plans/` holds the implementation plans that were actually
  executed, each broken into TDD tasks, by dispatching a fresh sub-agent per
  task, reviewing every task's diff for spec compliance and quality, running
  fix rounds where reviews found problems, and finishing each plan with a
  whole-branch review before merge. Several real bugs were caught that way
  (a React StrictMode double-run that broke sign-in, word-order-sensitive
  search, an over-broad IAM grant, a cache-policy rule CloudFront rejects).
- Commits carry `Co-Authored-By: Claude` trailers. The human role was product
  decisions, design approval, the reviews' final say, the manual console
  steps (Google OAuth client, DNS), and live smoke testing.

If you're evaluating AI-assisted development, the plans and the commit
history are the interesting part.

### Removing a book

```bash
cd indexer
.venv/bin/python -m ebook_indexer remove --config ../config.yaml <book-id-or-rel-path>
scripts/publish-new.sh   # from the repo root, to rebuild the catalog
```

`remove` deletes the book's current S3 object (leaving a delete marker, never
deleting a version) and drops its entry from the manifest. The catalog is then
rebuilt from the manifest, so the book disappears from the site and nobody is
notified. The old version stays recoverable for 30 days. `remove` replaces the
old `prune --delete`; `prune` no longer exists.

### The library lives in S3

S3 is the master copy. The books bucket holds the files and a manifest
(`manifest/library.json`, with a stored cover thumbnail per book under
`manifest/covers/`). New books go into an inbox folder (`inbox_root` in
`config.yaml`); `ebook_indexer ingest` uploads them, records them in the
manifest, and empties the inbox. `index` builds the catalog from the manifest,
not from a local scan, and refuses to run if the manifest is missing or empty,
so a wrong bucket can never publish an empty catalog. `scripts/publish-new.sh`
runs ingest, index and publish in one step. `migrate` and `verify-migration`
are the one-off tools that moved the original on-disk library into S3.

3D-print model sets (STL/3MF/OBJ packs) share the same bucket, manifest and
catalog. Set `models_inbox_root`, drop sets in, and `ebook_indexer ingest-models`
uploads them under `models/`; the site gets a Books / Models switch. See "Adding
models" in [docs/operations/s3-master-runbook.md](docs/operations/s3-master-runbook.md).

### Protection and restore

- **Versioning plus Object Lock.** The books and backup buckets are versioned
  and use Object Lock in compliance mode with 30 days default retention, so a
  version cannot be deleted by anyone, root included, for 30 days.
- **Weekly retention extender.** A Lambda pushes every current version's
  retain-until out to now + 37 days, so even a malicious delete cannot destroy
  the current library within 30 days.
- **Publish-only credentials.** Day-to-day publishing runs as the IAM user
  `lit-publisher` (key in `pass`, handed to the AWS CLI by
  `scripts/aws-publisher-credentials.sh`). It can write and delete current
  objects, but is explicitly denied `s3:DeleteObjectVersion` and any change to
  versioning, lifecycle, Object Lock, or bucket policy. Run it with
  `AWS_PROFILE=lit-publisher`. Deploys and `scripts/deploy-web.sh` need admin
  credentials, which should sit behind MFA.
- **Point-in-time restore.** `ebook_indexer restore --config ../config.yaml --to
  <ISO-8601 time with timezone>` prints a plan; add `--apply` to copy the
  versions from that time forward, then run `scripts/publish-new.sh`. It never
  deletes a version.

The step-by-step setup is in
[`docs/operations/s3-master-runbook.md`](docs/operations/s3-master-runbook.md).

**Residual risks.**

- **Whole-account loss.** Object Lock protects against deletes inside the
  account, not against losing the account itself. This is mitigated by root MFA
  with no root access keys, and by the fact that the books can be downloaded
  again from their original sources.
- **Restore of large files is only tested against a fake.** Restore copies
  with `ChecksumAlgorithm` set, including multipart copies, and that has only
  been checked against a fake S3 in the offline tests. The restore drill in the
  runbook (step 6, item 6) uses a 9 MiB object so that it exercises the real
  multipart copy path; do it before relying on restore.
- **Tagging.** No code tags objects today. If objects are ever tagged,
  restore will additionally need `s3:GetObjectVersionTagging` on the
  `lit-publisher` policy.

## Deploy your own

Prerequisites: an AWS account with CLI credentials, a Route 53 hosted zone
for your domain, Node 22, Python 3.11+ with [`uv`](https://docs.astral.sh/uv/),
and a Google Cloud project.

1. **Configure.** Copy `infra/config.example.json` → `infra/config.local.json`
   and `config.example.yaml` → `config.yaml`; fill in your account, domain,
   hosted zone, Cognito domain prefix, and the first allowed email. Both files
   are gitignored.
2. **Google OAuth client.** In Google Cloud Console create an OAuth consent
   screen (External, published) and a *Web application* client whose redirect
   URI is `https://<cognito-prefix>.auth.<region>.amazoncognito.com/oauth2/idpresponse`.
   Store it: `aws secretsmanager create-secret --name ebook-share/google-oauth --secret-string '{"client_id":"…","client_secret":"…"}'`.
3. **Signing key.** `scripts/make-signing-key.sh` (private key → Secrets
   Manager, public key → `config.local.json`).
4. **Deploy infra.** `cd infra && npm ci && npx cdk bootstrap && npm run deploy`,
   then `python3 scripts/apply-outputs.py` to point the indexer at the new buckets.
5. **Index and publish the library.** `cd indexer && uv venv .venv && uv pip install --python .venv/bin/python -e '.[dev]'`,
   then `.venv/bin/python -m ebook_indexer index --config ../config.yaml` and
   `… publish --config ../config.yaml` (resumable; the first run enriches every title).
6. **Deploy the web app.** `cd web && npm ci`, then `scripts/deploy-web.sh`.
7. **Invite people.** `aws ssm put-parameter --name /ebook-share/allowed-emails --type String --overwrite --value "you@example.com,friend@example.com"`.
8. **Make yourself an admin** (after signing in once): `scripts/make-admin.sh you@example.com`, then sign out and back in.

`infra/README.md` has the operational details (rotating the signing key,
removing an account, what must never be renamed after the first deploy).

## Development

```bash
cd indexer && .venv/bin/pytest -q          # Python indexer
cd infra   && npm test && npm run typecheck && npx cdk synth   # CDK + Lambdas
cd web     && npm test && npm run typecheck && npm run build   # SPA
cd web     && npm run dev                   # local SPA against the live catalog/API (needs config)
```

Every suite runs offline — no AWS credentials, no network.

GitHub Actions runs the same three suites, both typechecks, `cdk synth` (against the
example config), and the web build on every push and pull request; Dependabot opens
weekly grouped update PRs for the three package manifests and the workflow actions.

## Security notes and known trade-offs

- Only `index.html`, the hashed JS/CSS bundle, `robots.txt` (`Disallow: /`),
  and the privacy/terms pages are public. Catalog, covers, and books require
  sign-in.
- Session cookies live 2 hours and are renewed every 90 minutes while the app
  is open. Sign-out clears them via an unauthenticated `DELETE /api/session`
  (it only clears cookies, so it works even without a valid Google session).
  Removing someone from the allowlist only stops *new* accounts from being
  created; to revoke someone who has already signed in, delete their Cognito
  user (`admin-delete-user`) — their session cookie then expires within at
  most 2 hours and their tokens stop refreshing.
- The books bucket is private; the only way to a file is a presigned URL
  minted for a signed-in user, and every download is logged.
- CloudWatch alarms email the owner on any Lambda error, any API 5xx, and when
  month-to-date charges pass $5 (`infra/README.md` has the two one-time setup steps).
- Category edits are attributed (who/when) and admin actions require the
  `admins` group claim on the ID token; the API checks it, the UI only hides
  buttons.
- The notifications Lambda may list Cognito users (to fan out) and read the
  library table; the indexer reaches it only through `lambda:InvokeFunction`
  with your own AWS credentials.
- Every Lambda writes structured JSON events (`event` field) to CloudWatch
  Logs; the two Kindle Lambdas keep them 3 months.

## What I'd do differently

Some of these are design calls I stand by but would weigh differently a second
time; others are things the project taught me by breaking.

**Signed cookies for the catalog, rather than an authenticated API.** The
catalog and cover images are served straight from CloudFront behind a signed
cookie, which is why browsing feels instant and costs almost nothing. The price
is a second credential with its own lifetime, and a whole class of bugs where
the cookie and the ID token disagree about whether you are signed in. It also
forced a CloudFront function to block percent-encoded paths that route around
the gate. An authenticated API in front of the catalog would have been slower
and dearer, but there would be exactly one thing to get right instead of two.
I would still choose the cookie for a library this size, and I would budget for
the edge cases from the start rather than discovering them.

**Keeping search in the browser.** The whole catalog is about a megabyte, so it
loads once and every search after that is instant with no request at all. That
holds beautifully at 1,300 books and would stop holding somewhere in the tens of
thousands, at which point the answer is a real index rather than a bigger
download. Knowing where a decision expires is more useful than knowing it was
right.

**A cache policy CloudFront quietly rejects.** The API behaviour allow-lists
request headers while disabling caching, which CloudFront refuses; the fix was a
one-second maximum rather than zero. Nothing in the local build objected. The
lesson was not about caching but about feedback: an offline synthesis proves a
template is well-formed, not that the service will accept it.

**A cache that remembered failures forever.** Metadata enrichment cached every
lookup, misses included, so re-runs would never re-query. That was a deliberate
kindness to the upstream services and it silently froze one bad afternoon into
permanent state: when Google Books rate-limited the indexing run, every failure
was recorded as "this book has no description" and never retried. Descriptions
sat at 31% and I assumed the feature half-worked. It had never worked at all —
every description in the library came from metadata already inside the files.
If you cache a negative result, record *why* it was negative, or you will cache
an outage as a fact.

**Uniform card heights are load-bearing.** Rendering all 1,300 covers at once is
fine on a desktop and heavy on a phone, so the grid now renders only the rows
near the viewport. That requires knowing how tall a row is, and the cards turned
out to have fifteen different heights: titles wrapping to two lines, author
lists to four, format badges wrapping at phone widths, and covers stretched by
placeholder text. The feature was impossible until the cards were made exactly
uniform. A layout that merely looks tidy is not the same as one that is
measurably regular, and only the second kind can be optimised.

**Tests that ran the wrong code.** Work happened in git worktrees, and the
Python virtualenv held an absolute path to the main checkout. Tests collected
from the branch imported the package from `main`, so a suite could pass while
exercising code that was not under review. Nothing failed; the reassurance was
simply false. A test harness that can silently test the wrong thing is worse
than one that is merely missing.

**Where the review effort actually paid.** Reviewing each change on its own
caught ordinary mistakes, but the findings that mattered came from looking at a
whole branch at once: a failed page load being stored as "you have no devices",
so the next save deleted the rest; two browser tabs silently overwriting each
other's device list. Neither is visible from any single commit. Budget for the
wide, boring look at the end, not only the sharp look at each piece.

**What I would keep without hesitation.** Writing the design down before
building, so disagreements happened in prose rather than in code. Structured
JSON logs from day one, which turned "descriptions seem low" into a countable
question. And verifying user-visible behaviour in a real browser against the
live site: a content security policy, a card's height and a scroll position are
all things a test suite will cheerfully confirm while the page is broken.

## License

[MIT](LICENSE) — free to use, modify, and share. Please don't use it to share
content you don't have the right to share.
