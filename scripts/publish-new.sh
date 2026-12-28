#!/usr/bin/env bash
# Ingest the inbox into S3, then index from the manifest and publish: one command after dropping new
# folders into the inbox. A failed ingest stops the script (set -e) before index.
# Afterwards, tell the site which books are new so everyone gets a notification.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/indexer"
BEFORE=$(mktemp)
trap 'rm -f "$BEFORE"' EXIT
python3 -c "import json,os,sys;p='../metadata/added.json';json.dump(json.load(open(p)) if os.path.exists(p) else {}, open(sys.argv[1],'w'))" "$BEFORE"
.venv/bin/python -m ebook_indexer ingest --config ../config.yaml
.venv/bin/python -m ebook_indexer index --config ../config.yaml
after=$(python3 -c "import json;print(len(json.load(open('../metadata/added.json'))))")
before=$(python3 -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "$BEFORE")
echo "new books: $((after - before))"
.venv/bin/python -m ebook_indexer publish --config ../config.yaml
echo "published — CloudFront invalidation requested for catalog.json"
REGION=$(.venv/bin/python -c "import yaml;print(yaml.safe_load(open('../config.yaml')).get('aws_region','us-east-1'))" 2>/dev/null || echo us-east-1)
.venv/bin/python "$ROOT/scripts/notify-books-added.py" --before "$BEFORE" --added ../metadata/added.json --region "$REGION" || true
# metadata/ only changes when a publish changes it, so this is the moment to back it
# up. A failed backup must not fail the publish: the books are already live.
"$ROOT/scripts/backup.sh" || echo "WARNING: backup failed - run scripts/backup.sh by hand" >&2
