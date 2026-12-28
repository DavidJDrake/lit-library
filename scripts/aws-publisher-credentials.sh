#!/usr/bin/env bash
# AWS CLI credential_process helper for the publish-only IAM user lit-publisher.
# `pass show aws/lit-publisher` holds two lines: access key id, then secret access key.
# Prints only the credential_process JSON. Never writes a file; no xtrace.
set -euo pipefail

entry="$(pass show aws/lit-publisher)"
key_id="$(printf '%s\n' "$entry" | sed -n '1p' | tr -d '\r')"
secret="$(printf '%s\n' "$entry" | sed -n '2p' | tr -d '\r')"
unset entry

if [ -z "$key_id" ] || [ -z "$secret" ]; then
  echo "aws-publisher-credentials: pass entry aws/lit-publisher is missing the key id or secret" >&2
  exit 1
fi

printf '{"Version":1,"AccessKeyId":"%s","SecretAccessKey":"%s"}\n' "$key_id" "$secret"
