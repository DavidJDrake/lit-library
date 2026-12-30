#!/usr/bin/env bash
# Ingest the inbox into S3, then index from the manifest and publish: one command after dropping new
# folders into the inbox. A failed ingest stops the script (set -e) before index.
# When models_inbox_root is set (non-empty) in config.yaml, 3D-model sets are ingested too
# (ingest-models, after ingest; a failed set stops the script, a warning such as a stray file does not).
# Afterwards, tell the site which books and models are new so everyone gets a notification.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/indexer"
BEFORE=$(mktemp)
trap 'rm -f "$BEFORE"' EXIT
python3 -c "import json,os,sys;p='../metadata/added.json';json.dump(json.load(open(p)) if os.path.exists(p) else {}, open(sys.argv[1],'w'))" "$BEFORE"
.venv/bin/python -m ebook_indexer ingest --config ../config.yaml
# Parsed, not grepped: models_inbox_root: "" (or null, or commented out) means no models inbox.
if .venv/bin/python -c "import sys,yaml;sys.exit(0 if (yaml.safe_load(open('../config.yaml')) or {}).get('models_inbox_root') else 1)"; then
  .venv/bin/python -m ebook_indexer ingest-models --config ../config.yaml
fi
.venv/bin/python -m ebook_indexer index --config ../config.yaml
# Report only: never let it stop the publish (a missing or odd catalog just counts everything as books).
.venv/bin/python "$ROOT/scripts/notify-books-added.py" --count-only --before "$BEFORE" --added ../metadata/added.json --catalog ../out/catalog.json || echo "new books: ? (count failed)"
.venv/bin/python -m ebook_indexer publish --config ../config.yaml
echo "published — CloudFront invalidation requested for catalog.json"
REGION=$(.venv/bin/python -c "import yaml;print(yaml.safe_load(open('../config.yaml')).get('aws_region','us-east-1'))" 2>/dev/null || echo us-east-1)
.venv/bin/python "$ROOT/scripts/notify-books-added.py" --before "$BEFORE" --added ../metadata/added.json --region "$REGION" || true
# metadata/ only changes when a publish changes it, so this is the moment to back it
# up. A failed backup must not fail the publish: the books are already live.
"$ROOT/scripts/backup.sh" || echo "WARNING: backup failed - run scripts/backup.sh by hand" >&2
