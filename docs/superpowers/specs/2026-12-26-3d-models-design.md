# 3D print models in Lit — design

Status: draft for Jay's approval · 2026-12-26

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

- Existing architecture stays: static `catalog.json` built by the Python indexer, S3
  Intelligent-Tiering for files, 15-minute presigned download links from the download Lambda,
  CloudFront-gated covers, Google sign-in with the SSM allowlist. Running cost stays in the
  low single dollars per month.
- Sizes are far larger than books. Measured: Humble "Lovecraftian Horrors: STL Miniatures Mega
  Bundle by NSMiniatures" is 17 ZIPs / 53.5 GB (~3 GB per ZIP); "3D Printable Dungeons & Dragon
  Lairs Terrain Bundle" is 43 ZIPs / 7.3 GB. Other sources (Patreon, MyMiniFactory, others on
  disk) are not yet measured. Uploads and downloads of multi-GB single files must work.
- The home disk has ~204 GB free with the ebook library at 216 GB. Model files need not live
  on the same disk as the ebooks.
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

A second library root for models, separate from `~/projects/ebooks`, configured in
`config.yaml` (e.g. `models_root:`). Layout mirrors the books — the top-level folder is the
collection it came in — with the source recorded alongside:

```
<models_root>/
  Lovecraftian Horrors STL Miniatures by NSMiniatures/     <- collection (Humble bundle)
    Deep One Hybrid.zip                                    <- set
    ...
  Loot Studios - 2026-11 Frostfall/                        <- collection (Patreon month)
    Frost Giant Jarl/                                      <- set as a folder
```

The collection's source (Humble, Patreon, MyMiniFactory, Kickstarter, other) and creator are
pinned in an overrides file (below) rather than parsed from folder names. *[Claude's call:
separate root keeps the ebook tree pure and lets models sit on another disk.]*

### Catalogue

Each set is one catalogue item with `kind: "model"` (books are `kind: "book"`, the default).
Fields: id (same `book_id(collection, normalize_name(name))` scheme), title, creator (in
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

In order of preference, the indexer takes the first that exists:

1. An image inside the set (most commercial STL packs ship promo renders; choose the largest
   JPG/PNG, preferring names like `render`, `preview`, `cover`, or the set's own name).
2. A vendor image saved next to the set (`<set>.jpg|png`), e.g. downloaded from the Humble
   product tile when the bundle is added.
3. A render generated from the largest STL/3MF/OBJ in the set — plain, neutral grey, fixed
   three-quarter camera.
4. A placeholder.

Previews become WebP thumbnails the same way covers are today, behind the same CloudFront
cookie gate. *[Claude's call; the renderer library is the builder's.]*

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

`publish-new.sh` scans both roots. Model files upload to the books bucket under a `models/`
prefix in Intelligent-Tiering; multipart upload is required at these sizes. Notifications say
"N new models" separately from "N new books" (or one line covering both); a publish that adds
only models must not say "0 new books". Backup (`backup.sh`) covers the models overrides file;
whether model files are part of the off-site backup is the builder's call to raise with Jay
(they are re-downloadable from most sources).

### Adding the Humble model bundles

After the feature ships, Claude downloads both Humble model bundles through the secure browser
(the existing `fetch2.py` path, which already handles signed URLs and resume), saves the Humble
product image per item as the vendor preview, writes collection-level overrides (creator
NSMiniatures; source Humble; type Miniatures / Terrain), and publishes. ~61 GB.

## Left to the builder

- The STL renderer and its packaging (it runs on Jay's machine at index time, never in AWS).
- Zip compression level for folder sets; how an existing ZIP containing nested ZIPs is treated.
- How `kind` is threaded through the web code (separate provider vs one filtered list).
- Exact facet set and card layout within the Models view, reusing existing components.
- Tests in the existing offline style (indexer pytest, infra vitest, web vitest).
