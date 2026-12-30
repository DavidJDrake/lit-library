# 3D print models in Lit — design

Status: draft for Jay's approval · 2026-12-26 · revised 2026-12-27 to build on the S3-master
library (PR #86): S3 is the only copy of every file, so there is no local models folder.

## Intent

Jay collects 3D-printable model sets opportunistically — a good Humble deal, a Patreon tier, a
MyMiniFactory sale — as things he *may* want to print one day. He wants them in Lit the same way
the ebooks are: first and foremost his own organised archive, with family and friends able to
browse and download without asking him.

Because sets are collected on impulse and chosen later, the way back into the collection is
**browsing**, not searching: "what have I got that would be fun to print?" A set without a
picture is a set nobody picks. The preview image is the most important metadata.

## Goals

- Every model set Jay owns appears in Lit as one card, with a preview image, the creator, and
  the source it came from.
- Any allow-listed user can download a set with one click, exactly like a book today.
- Adding a set is as cheap as adding books is today: drop files in a folder, run
  `publish-new.sh`. No per-model hand tagging is required for a set to be usable.
- Models live in their own section of the site, so they don't crowd book browsing, search and
  "new books" notifications.

## Non-goals

- Slicing, print settings, printer profiles, or tracking what has been printed.
- Browsing or downloading individual parts inside a set. The slicer is where parts get chosen.
- Fetching sets from third-party sites on demand (see Approaches: deferred, not rejected).
- Re-hosting free models (Thingiverse etc.) that anyone can get.

## Anti-goals

- Book browsing getting worse: models mixed into book search, book category counts, Send to
  Kindle, or "N new books" notifications.
- A collection that only stays current with manual upkeep (hand-written tags, hand-made
  previews for every set).
- Anything that widens what Claude's secure-browser can reach (relevant to the deferred remote
  fetch; see below).

## Constraints

- Builds on the S3-master library (`docs/superpowers/specs/2026-12-26-s3-master-library-design.md`):
  S3 is the master copy, `manifest/library.json` is the record of what exists, new files arrive
  through an inbox that is emptied once each upload is verified, and Object Lock plus the weekly
  retention job protect `books/`, `models/` and `manifest/`. Models add no second copy anywhere.
- Existing architecture stays: static `catalog.json` built by the Python indexer from the
  manifest, S3 Intelligent-Tiering for files, 15-minute presigned download links from the download Lambda,
  CloudFront-gated covers, Google sign-in with the SSM allowlist. Running cost stays in the
  low single dollars per month.
- Sizes are far larger than books. Measured: Humble "Lovecraftian Horrors: STL Miniatures Mega
  Bundle by NSMiniatures" is 17 ZIPs / 53.5 GB (~3 GB per ZIP); "3D Printable Dungeons & Dragon
  Lairs Terrain Bundle" is 43 ZIPs / 7.3 GB. Other sources (Patreon, MyMiniFactory, others on
  disk) are not yet measured. Uploads and downloads of multi-GB single files must work.
- Local disk is only a staging area: ~198 GB free on the Linux disk. A set is on disk from
  download until its upload is verified, then deleted. Large bundles are staged and ingested one
  collection at a time so staging never needs more than the largest collection (~54 GB).
- Publishing runs from the main checkout only, via `scripts/publish-new.sh` (Jay has an allow
  rule for it by absolute path).

## Approaches considered

1. **Remote fetch on request** (originally chosen as "A": an on-demand Fargate container that
   signs in to the source with credentials from a dedicated 1Password service account, fetches
   the set to a 7-day S3 cache, and notifies the requester). Rejected *for now* on cost: at
   ~$0.004/GB-month settled in Intelligent-Tiering, storing even 1 TB is ~$4/month, while remote
   fetch means a container fetcher, per-source logins from AWS addresses (captcha / new-device
   email risk), session persistence, a second service account and a change to the root-owned
   secure-browser helper — plus upkeep whenever a site changes its login. Lit's own history
   repeats this: the original "upload on request" ebook design was dropped for the same reason.
2. **Store everything** — models become a second kind of item in the same catalogue and
   download path. Small build, reuses everything.
3. **Store everything now, remote fetch later if the storage bill or collection size
   justifies it.** **Chosen by Jay.** Build 2 so that a set's file location is a field on the
   item, so a later "remote" item type slots in without reshaping the catalogue.

Decisions already made for the deferred remote-fetch work, recorded so they aren't re-litigated:
fetcher runs in AWS on Fargate (not Lambda: 15-minute / 10 GB limits; not the home machine: must
work when it's off); requests go straight through with no approval; credentials come from
1Password via **three vaults** — `secure-browser` (Claude only), `shared` (both, e.g. Humble),
`lit` (Lit fetcher only) — each side's service account reading its own vault plus `shared`;
the secure-browser helper (`/opt/secure-browser/bin/login`, single `SECURE_BROWSER_VAULT`) would
need to read a list of vaults, reviewed and installed by Jay.

## Design

### What a "set" is

The unit is a set as sold: one Humble item, one Patreon monthly release, one MyMiniFactory
purchase. On disk a set is **either a ZIP or a folder**. Humble delivers one ZIP per item
already (Lovecraftian Horrors: 17 sets; D&D Lairs: 43 sets). For a folder of loose files, the
publish step zips it (stored, no recompression — STL compresses fine but 3MF is already
zipped; builder's call on compression level) so a download is always one file. *[Claude's call]*

### Where the files live

Model files live only in S3, in the books bucket under `models/<collection>/<set>.zip`. That
prefix is already covered by Object Lock retention and by the publisher's permissions from the
S3-master work, so nothing in infra changes for storage.

New sets arrive through a **models inbox**, a second inbox next to the books one, configured as
`models_inbox_root` in `config.yaml`. A separate inbox keeps the book scanner from mistaking a
ZIP of STLs for a comic archive. Its layout is the same as the books inbox: the top-level folder is
the collection.

```
<models_inbox_root>/
  Lovecraftian Horrors STL Miniatures by NSMiniatures/     <- collection (Humble bundle)
    Deep One Hybrid.zip                                    <- set
    Deep One Hybrid.jpg                                    <- optional vendor preview
  Loot Studios - 2026-11 Frostfall/                        <- collection (Patreon month)
    Frost Giant Jarl/                                      <- set as a folder (zipped at ingest)
```

Ingest per set: zip a folder set to a temporary file in the inbox → hash → build the preview
(the only moment the files are local, so it must happen here) → multipart upload to
`models/...` → verify size and SHA-256 → upload the preview to `manifest/covers/<sha256>.webp` →
save the manifest → delete the local files. This is the books ingest order, and it keeps the
same guarantees: no symlinks are followed, unlinks stay inside the inbox, a failure leaves the
local copy in place, and a duplicate whose S3 copy is missing gets re-uploaded.

The collection's source (Humble, Patreon, MyMiniFactory, Kickstarter, other) and creator are
pinned in an overrides file (below) rather than parsed from folder names.

### Catalogue

Each set is one manifest entry with `kind: "model"`. `ManifestEntry.kind` already exists and is
reserved for this; books are `"book"`. The entry's `meta` holds what the indexer would otherwise
read from the file (title, preview present, part count, file types), since the file is never
local again after ingest. Each set becomes one catalogue item.
Fields: id (same `book_id(collection, normalize_name(name))` scheme, with `name` given as
`<set>.zip` so a dot inside the set name is not taken for an extension *[revised 2026-12-29]*), title, creator (in
`authors`), collection (in `bundle`), source, scale if known (e.g. 32 mm), supported/unsupported
if known, size, file key, preview URL, `added_at`. Models get **no** book category; they have
their own optional `type` facet (Miniatures, Terrain, Props, Other), defaulting to unset.

Model items go into the same `catalog.json` *[Claude's call: one file, one cookie gate, one
load; ~60 sets now, a few thousand later is still small]*, and the site filters by `kind`.

Metadata comes from: the folder/file name (title-cased, cleaned), the collection, and a
`metadata/models-overrides.yaml` with the same shape as `overrides.yaml` (title, creator,
source, scale, supported, type, preview) keyed by item id or by collection for collection-wide
values. Jay is not expected to fill this in per set; collection-level entries (creator, source)
are the normal case.

### Preview images

In order of preference, the indexer takes the first that exists *[revised 2026-12-29: sidecar
first — Jay to confirm]*:

1. A vendor image saved next to the set (`<set>.jpg|jpeg|png|webp`), e.g. downloaded from the
   Humble product tile when the bundle is added. It was put there deliberately, so it wins.
2. An image inside the set (most commercial STL packs ship promo renders; choose the largest
   JPG/PNG/WebP of at least 10 KB, preferring names like `render`, `preview`, `cover`, or the
   set's own name).
3. A render generated from the largest STL in the set — plain, neutral grey, fixed
   three-quarter camera. (3MF and OBJ are not rendered.)
4. A placeholder.

Previews are made at ingest, before the local files are deleted, and stored as WebP thumbnails
at `manifest/covers/<sha256>.webp` exactly like book covers, behind the same CloudFront cookie
gate. On the site a model's preview is published as `/covers/<id>-<sha256 of the preview>[:12].webp`
(books keep `/covers/<id>.webp`): covers are cached for a year and CloudFront ignores query
strings, so a changed preview needs a new URL. *[revised 2026-12-29]* Changing a preview later means dropping a vendor image into the inbox under the set's
name, which updates the entry without re-uploading the set. *[Claude's call; the renderer
library is the builder's.]* Option 1 must read images from the ZIP without extracting it
whole: a 3 GB set should not need 3 GB more of staging.

### Site

- A **Books / Models** switch in the header. Books is the default and behaves exactly as today.
- Models view: a grid of preview cards (image, title, creator, collection, size), with search
  and facets for creator, collection, source, type and scale. The existing card/grid components
  are reused where they fit.
- A set's detail shows the preview larger, the metadata, the download size, and a Download
  button. No Send to Kindle, no edition picker, no category editing.
- Download uses the existing `POST /api/download` path (presigned S3 URL, logged to DynamoDB).
  Multi-GB files are fine for a presigned URL; the builder should confirm the 15-minute
  validity only has to cover *starting* the download, and check the hidden-iframe download
  method works for multi-GB files.

### Publishing and notifications

`publish-new.sh` runs both ingests (books, then models) and then builds the index from the
manifest, as it does for books today. Uploads use the same transfer settings as books (8 MiB
multipart parts, Intelligent-Tiering, SHA-256 checksums). Notifications say "N new models"
separately from "N new books"; a publish that adds only models must not say "0 new books".

`remove`, `restore --to` and the parity checks already work on manifest entries of any kind.
The builder confirms each against `kind: "model"` entries and adds the tests.

**Protection and cost.** Model files get the same protection as books: versioned, locked for at
least 30 days, recoverable with `restore`. The cost is that a removed or replaced set is still
billed until its lock runs out, about 30–37 days. At roughly $0.004 per GB-month that's ~$0.25
for the whole 61 GB of Humble sets, so no exception for models is worth its complexity. Model
files are not copied to the backup bucket, which keeps metadata and tables only; the versioned,
locked books bucket is their protection, as for books.

### Adding the Humble model bundles

After the feature ships *and the S3-master migration is done* (publishing is blocked until
then), Claude downloads the Humble model bundles through the secure browser into the models
inbox, one collection at a time. Downloads use signed URLs collected from the page's download
buttons, and curl resumes interrupted transfers. Claude saves the Humble product image per item
as the vendor preview, writes collection-level overrides (creator NSMiniatures; source Humble;
type Miniatures / Terrain), and publishes. Each collection's local copy is deleted by ingest
before the next is downloaded. ~61 GB uploaded in total, never more than ~54 GB on disk at once.

## Left to the builder

- The STL renderer and its packaging (it runs on Jay's machine at index time, never in AWS).
- Zip compression level for folder sets; how an existing ZIP containing nested ZIPs is treated.
- How `kind` is threaded through the web code (separate provider vs one filtered list).
- Exact facet set and card layout within the Models view, reusing existing components.
- Whether folder sets are zipped at ingest, or uploaded as folders and zipped on download (zip
  at ingest is the default; the download path stays one presigned URL).
- Tests in the existing offline style (indexer pytest with the `tests/s3fakes.py` fakes, infra
  vitest, web vitest).
