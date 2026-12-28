# S3-master library runbook

S3 is the master copy of the library. The books bucket holds the files and
`manifest/library.json`; the local folder is only a staging inbox. This runbook
takes the live account from the old layout (library on disk, `publish` uploads
it) to the new one, and covers day-to-day use afterwards.

Who does what: Jay runs everything unless a step says **(Claude runs)**. Nothing
here is run by a script on its own, and no step deletes local files without
Jay's explicit OK (step 6).

Conventions used below:

- Bucket names are never typed in by hand. They are stack outputs
  (`BooksBucketName`, `BackupBucketName`, `SiteBucketName`) in
  `infra/outputs.json`, which `npm run deploy` writes. Set them once per shell:

  ```bash
  cd ~/projects/ebook-share
  out() { python3 -c "import json,sys;print(next(iter(json.load(open('infra/outputs.json')).values()))[sys.argv[1]])" "$1"; }
  BOOKS=$(out BooksBucketName); BACKUP=$(out BackupBucketName)
  ```

- `<region>` (used in the profiles below) is the stack's region: `region` in
  `infra/config.local.json`, which should equal `aws_region` in `config.yaml`.
- Publishing is blocked from the moment this branch merges until step 6 is done.
  `ingest` and `index` refuse to run (exit 2) while there is no manifest, so
  `scripts/publish-new.sh` fails by design in that window. Do not work around it.
- `admin` means your existing admin credentials (the `funandgames` IAM user, or
  the `lit-admin` role once step 4 is done). `lit-publisher` means the
  publish-only user from step 3.
- None of the scripts or the indexer select an AWS profile; they use the default
  credential chain. Day-to-day publishing therefore runs with
  `AWS_PROFILE=lit-publisher` set. `scripts/deploy-web.sh` and `cdk deploy`
  stay admin-only, because they need deletes and IAM changes that
  `lit-publisher` is denied.

## 1. Deploy (Jay, admin)

The stack now includes the weekly retention Lambda (`Retention`) and the
publish-only IAM user (`Publisher`, user name `lit-publisher`).

```bash
cd infra && npm run deploy
python3 ../scripts/apply-outputs.py     # copies bucket names into ../config.yaml
```

Verify:

```bash
aws iam get-user --user-name "$(out PublisherUserName)"
aws cloudformation describe-stack-resources --stack-name <stack-name> \
  --query "StackResources[?ResourceType=='AWS::Lambda::Function' && starts_with(LogicalResourceId,'RetentionFn')].PhysicalResourceId" \
  --output text
```

The first shows the `lit-publisher` user; the second prints the retention
function's name (exactly one; `<stack-name>` is the top-level key in
`infra/outputs.json`). Do not filter on `contains(FunctionName,'Retention')`,
which also matches the `LogRetention` helper CDK adds. The books and backup buckets are `RETAIN`, so the deploy does not
replace them.

## 2. Enable Object Lock on the books and backup buckets (Jay, admin)

```bash
LOCK='{"ObjectLockEnabled":"Enabled","Rule":{"DefaultRetention":{"Mode":"COMPLIANCE","Days":30}}}'
aws s3api put-object-lock-configuration --bucket "$BOOKS"  --object-lock-configuration "$LOCK"
aws s3api put-object-lock-configuration --bucket "$BACKUP" --object-lock-configuration "$LOCK"
```

Verify:

```bash
aws s3api get-object-lock-configuration --bucket "$BOOKS"
aws s3api get-object-lock-configuration --bucket "$BACKUP"
```

Each must show `"ObjectLockEnabled": "Enabled"` and a default retention of
`COMPLIANCE`, `30` days.

Why the CLI and not CDK: changing `ObjectLockEnabled` on a bucket in
CloudFormation can force a replacement, and these buckets are `RETAIN` and hold
the library. Doing it once by hand avoids any chance of a replacement.

This cannot be undone. Once enabled, Object Lock cannot be turned off, and
compliance-mode retention cannot be shortened or removed by anyone, including
root. Every object version written from now on is undeletable for 30 days. The
weekly retention Lambda pushes each current version's retain-until out to
now + 37 days, so a delete issued today cannot destroy the current library
inside 30 days. Noncurrent versions are not extended; they expire as the
lifecycle rules say (30 days on the books bucket, 90 on the backup bucket).

Lock the existing versions now instead of waiting up to a week. Invoke the
retention Lambda once (admin). The stack has no output for it, so find its name.
The filter uses `starts_with(..., 'RetentionFn')` because CDK also adds a
`LogRetention<hash>` helper function whose logical ID contains "Retention":

```bash
aws cloudformation describe-stack-resources --stack-name <stack-name> \
  --query "StackResources[?ResourceType=='AWS::Lambda::Function' && starts_with(LogicalResourceId,'RetentionFn')].PhysicalResourceId" \
  --output text
```

(`<stack-name>` is the top-level key in `infra/outputs.json`.) It must print
exactly one name. The function can run up to 15 minutes, longer than the CLI's
60 second read timeout (which would retry and invoke it again), so invoke it
asynchronously and watch the logs:

```bash
aws lambda invoke --function-name <name> --invocation-type Event /tmp/retention-out.json
aws logs tail /aws/lambda/<name> --follow
```

Wait for exactly 2 `retention.bucket` log lines, one for the books bucket and
one for the backup bucket (a `retention.bucket_failed` or
`retention.object_failed` line means something did not lock; read its error).
A `deadline reached` line means the run ran out of time before checking
everything: invoke the function again and wait for 2 fresh `retention.bucket`
lines without it. Then Ctrl-C. Then check one key:

```bash
KEY=$(aws s3api list-objects-v2 --bucket "$BOOKS" --prefix books/ --max-items 1 --query 'Contents[0].Key' --output text)
aws s3api get-object-retention --bucket "$BOOKS" --key "$KEY"
```

It must show `Mode: COMPLIANCE` and a `RetainUntilDate` about 37 days out. The
existing library is already under `books/`; if the bucket is somehow empty,
`KEY` is `None`, so skip this check and repeat it after step 6.

Check that the backup writers still work against the now-locked backup bucket
(admin; both write there):

```bash
scripts/backup.sh --dry-run        # must list uploads and exit 0
scripts/backup.sh                  # real run; must exit 0
```

Then invoke the backup Lambda once by hand and confirm it succeeds. Find its
name as above, with `starts_with(LogicalResourceId,'BackupFn')`:

```bash
aws cloudformation describe-stack-resources --stack-name <stack-name> \
  --query "StackResources[?ResourceType=='AWS::Lambda::Function' && starts_with(LogicalResourceId,'BackupFn')].PhysicalResourceId" \
  --output text
aws lambda invoke --cli-read-timeout 330 --function-name <name> /tmp/backup-out.json && cat /tmp/backup-out.json   # 5-min function; avoids a CLI retry re-running it
aws logs tail /aws/lambda/<name> --since 5m
```

The invoke must return `StatusCode 200` with no `FunctionError`, and the logs
must show no `AccessDenied`. If a writer fails, stop and fix it before step 3.

## 3. Create the publisher's access key (Jay)

1. IAM console, Users, `lit-publisher`, Security credentials, Create access key
   (use case: "Application running outside AWS"). Keep the page open.
2. Store the key in `pass`, two lines (access key id, then secret access key):

   ```bash
   pass insert -m aws/lit-publisher
   ```

3. Add the profile to `~/.aws/config`, using the absolute path to the repo
   script:

   ```ini
   [profile lit-publisher]
   region = <region>
   credential_process = /home/jay/projects/ebook-share/scripts/aws-publisher-credentials.sh
   ```

   The helper prints the credential JSON and writes no file. Do not run it by
   hand, because it prints the secret.
4. Close the console page. The secret is not shown again.

Verify:

```bash
AWS_PROFILE=lit-publisher aws sts get-caller-identity
AWS_PROFILE=lit-publisher aws s3api delete-object --bucket "$BOOKS" --key books/nothing --version-id 1
```

The first must show `user/lit-publisher`. The second must fail with
`AccessDenied`: the user is explicitly denied `s3:DeleteObjectVersion`.

## 4. Put the admin credentials behind MFA (Jay)

Goal: the long-lived `funandgames` key can do nothing except assume an admin
role, and assuming it requires MFA. Do the steps in order and stop at any
failed verification. Do not remove permissions or delete keys before the role
is proven to work.

### Variant A: authenticator app (virtual MFA)

`funandgames` keeps one access key, because `assume-role` needs long-term
credentials to start from. That key is reduced to "may assume `lit-admin`".

a. **Enroll the MFA device.** Console, IAM, Users, `funandgames`, Security
   credentials, Assign MFA device, Authenticator app. Then get its ARN:

   ```bash
   aws iam list-mfa-devices --user-name funandgames
   ```

   Use the `SerialNumber` value as `<mfa-device-arn>` below.
b. **Create the role `lit-admin`.** Attach `AdministratorAccess`. Trust policy
   (replace `<account-id>`), and set the maximum session duration to taste
   (1 hour is the default; up to 12):

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": {"AWS": "arn:aws:iam::<account-id>:user/funandgames"},
       "Action": "sts:AssumeRole",
       "Condition": {"Bool": {"aws:MultiFactorAuthPresent": "true"}}
     }]
   }
   ```

c. **Add the profile.** `<region>` is the stack's region: `region` in
   `infra/config.local.json` (the CDK app deploys to it), which should equal
   `aws_region` in `config.yaml`. In `~/.aws/config`, with `source_profile` naming the
   profile that holds the `funandgames` key (`default` if that is where it is).
   The CLI then asks for the MFA code itself and caches the session:

   ```ini
   [profile lit-admin]
   role_arn = arn:aws:iam::<account-id>:role/lit-admin
   source_profile = default
   mfa_serial = <mfa-device-arn>
   region = <region>
   ```

   Manual alternative, if you prefer explicit session credentials:

   ```bash
   aws sts assume-role --role-arn arn:aws:iam::<account-id>:role/lit-admin \
     --role-session-name admin --serial-number <mfa-device-arn> --token-code <6 digits>
   ```

   Export the returned `AccessKeyId`, `SecretAccessKey` and `SessionToken` as
   `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` in that
   shell only.
d. **Verify the role. Stop here if either command fails.**

   ```bash
   AWS_PROFILE=lit-admin aws sts get-caller-identity
   AWS_PROFILE=lit-admin aws iam list-users
   ```

   The first must show `assumed-role/lit-admin`; the second must list users.
e. **Only after d passes, restrict `funandgames` and rotate its key.**
   Remove `AdministratorAccess` from `funandgames` and give it this inline
   policy, which allows nothing but assuming the role:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Action": "sts:AssumeRole",
       "Resource": "arn:aws:iam::<account-id>:role/lit-admin"
     }]
   }
   ```

   (If you manage the MFA device from the CLI later, add the IAM self-service
   MFA actions then; the console works without them for an admin session.)
   Then rotate. Run these under `AWS_PROFILE=lit-admin`, because `funandgames`
   can no longer manage IAM. A user may hold at most two access keys, so list
   them first and delete any unused one before creating another:

   ```bash
   AWS_PROFILE=lit-admin aws iam list-access-keys --user-name funandgames
   AWS_PROFILE=lit-admin aws iam create-access-key --user-name funandgames
   ```

   Put the new key in
   `~/.aws/credentials` under the `source_profile` (or behind `pass` and a
   `credential_process`), re-run step d with the new key, and only then:

   ```bash
   AWS_PROFILE=lit-admin aws iam delete-access-key --user-name funandgames --access-key-id <old key id>
   ```
f. **Verify the end state.**

   ```bash
   AWS_PROFILE=default aws iam list-users    # AccessDenied (the plain funandgames profile)
   AWS_PROFILE=lit-admin aws iam list-users  # works, after an MFA prompt
   ```

   From now on `cdk deploy`, `npm run deploy` and `scripts/deploy-web.sh` run
   with `AWS_PROFILE=lit-admin`.

### Variant B: hardware security key (IAM Identity Center)

IAM users cannot use a hardware key from the CLI, so admin moves to IAM
Identity Center.

a. Console, IAM Identity Center, Enable (organization instance is fine for a
   single account).
b. Users, Add user: yourself. Register the hardware key under that user's MFA
   devices (Settings, Authentication, Configure MFA: require it at sign-in).
c. Permission sets, Create: `AdministratorAccess` (predefined). AWS accounts,
   assign your user with that permission set to this account.
d. Configure the CLI profile and sign in:

   ```bash
   aws configure sso      # session name, SSO start URL, region; name the profile lit-admin
   aws sso login --profile lit-admin
   AWS_PROFILE=lit-admin aws sts get-caller-identity
   AWS_PROFILE=lit-admin aws iam list-users
   ```

   The identity must show an `AWSReservedSSO_AdministratorAccess` assumed role
   and the user list must load.
e. **Gate:** only after d passes, delete the `funandgames` access key, and then
   the `funandgames` user itself:

   ```bash
   AWS_PROFILE=lit-admin aws iam list-access-keys --user-name funandgames
   AWS_PROFILE=lit-admin aws iam delete-access-key --user-name funandgames --access-key-id <key id>
   ```

   (Remove its console access, MFA device and attached policies before
   `aws iam delete-user`.) From then on use `AWS_PROFILE=lit-admin` for deploys,
   after `aws sso login --profile lit-admin`.

### Then

Once the plain admin key is gone you may make `lit-publisher` the default
profile (`export AWS_PROFILE=lit-publisher` in your shell rc) so plain
`scripts/publish-new.sh` works. Until then, prefix it as in step 7.

## 5. Root checks (Jay; Claude can read the report if asked)

1. Console, sign in as root, Security credentials: MFA must be enabled and
   there must be no root access keys.
2. Cross-check with the credential report:

   ```bash
   aws iam generate-credential-report
   aws iam get-credential-report --query Content --output text | base64 -d | head -2
   ```

   In the `<root_account>` row, `mfa_active` must be `true`, and
   `access_key_1_active` and `access_key_2_active` must be `false`.

Report the result back. If root MFA is off or a root key exists, fix that before
step 6. Root MFA is the control that matters for whole-account loss (see the
README's residual risks).

## 6. Migrate (Claude runs; deletion needs Jay's OK)

Prerequisites: steps 1 to 4 done, `config.yaml` has `books_bucket` and
`site_bucket` set, `library_root` points at the existing local library, and
`inbox_root` is set to a folder that exists. Create it now
(`mkdir -p <inbox_root>`): `ingest` exits 2 if the path is missing, and the
inbox must be a different folder from the library.
Every object uploaded by `migrate --apply` is locked for 30 days and cannot
be deleted early, so read the dry run carefully first.

Run as `lit-publisher`:

```bash
cd ~/projects/ebook-share/indexer
export AWS_PROFILE=lit-publisher
PY=.venv/bin/python
```

1. **Dry run.** Reports what would be uploaded and writes nothing:

   ```bash
   $PY -m ebook_indexer migrate --config ../config.yaml
   ```

   Read `matched`, `uploaded`, `mismatched_reuploaded` and `extra_in_s3`.
   `extra_in_s3` keys are listed and never deleted. The totals
   (`matched + uploaded + mismatched_reuploaded`) must equal the number of book
   files in the library (count them independently, for example with `find`).
   `migrate` exits 2 and writes nothing if the scan finds zero files, which
   catches a wrong `library_root`. If an empty or wrong manifest was written
   anyway, recover by delete-marking it, with no version id, so it can be
   migrated again:

   ```bash
   aws s3api delete-object --bucket "$BOOKS" --key manifest/library.json
   ```
2. **Apply.** Uploads missing files and writes `manifest/library.json`. It
   refuses if a manifest already exists:

   ```bash
   $PY -m ebook_indexer migrate --config ../config.yaml --apply
   ```

   A multi-GB upload that is interrupted leaves the local file and no manifest
   entry; re-run the same command.
3. **S3 parity re-check.** `verify-migration` compares catalogues only; it
   does not look at the objects in S3. Re-run the dry run, which checks every
   object's size and checksum against the local file even though a manifest
   now exists (it prints a note that `--apply` will refuse):

   ```bash
   $PY -m ebook_indexer migrate --config ../config.yaml
   ```

   It must print `uploaded: 0`, `mismatched_reuploaded: 0`, and `matched`
   equal to the number of entries in the manifest (the `<n>` in the next
   step's `catalogues match (<n> books)`). Anything else means stop and investigate the
   listed keys: a second `--apply` is refused while a manifest exists.
4. **Verify.** The catalogue built from the manifest must equal the one built
   from disk. It must print `catalogues match (<n> books)` and exit 0. Any
   `difference(s)` line means stop and investigate:

   ```bash
   $PY -m ebook_indexer verify-migration --config ../config.yaml
   ```
5. **Index and publish from the manifest.** `index` refuses (exit 2) if the
   manifest is missing or empty, so it cannot publish an empty catalogue:

   ```bash
   $PY -m ebook_indexer index --config ../config.yaml
   $PY -m ebook_indexer publish --config ../config.yaml
   ```

   Then open the site and confirm the book count and a download.
6. **Restore drill.** This is the real test that restore works, including the
   multipart copy path, which only objects of 8 MiB or more use. The throwaway
   object is therefore 9 MiB. Its versions stay under Object Lock for 30 days
   and cannot be deleted early; that costs pennies.

   The shell may be new since step 2, so set the bucket again:

   ```bash
   cd ~/projects/ebook-share
   out() { python3 -c "import json,sys;print(next(iter(json.load(open('infra/outputs.json')).values()))[sys.argv[1]])" "$1"; }
   BOOKS=$(out BooksBucketName)
   cd indexer; PY=.venv/bin/python; export AWS_PROFILE=lit-publisher
   KEY=books/_restore-drill/drill.bin
   head -c 9437184 /dev/urandom > /tmp/drill-orig.bin      # 9 MiB: forces the multipart copy
   SHA=$(sha256sum /tmp/drill-orig.bin | cut -d' ' -f1)
   aws s3api put-object --bucket "$BOOKS" --key "$KEY" --body /tmp/drill-orig.bin \
     --checksum-algorithm SHA256 --metadata sha256="$SHA" --storage-class INTELLIGENT_TIERING
   # BEFORE comes from S3's clock, not the local one (WSL2 clocks drift):
   # the first put's LastModified plus one second.
   LM=$(aws s3api head-object --bucket "$BOOKS" --key "$KEY" --query LastModified --output text)
   BEFORE=$(python3 -c 'import sys,datetime as d; t=d.datetime.fromisoformat(sys.argv[1].replace("Z","+00:00")).astimezone(d.timezone.utc); print((t+d.timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))' "$LM")
   echo "BEFORE=$BEFORE"; sleep 5                           # the overwrite must land after BEFORE
   printf 'overwritten' > /tmp/drill-new.bin
   aws s3api put-object --bucket "$BOOKS" --key "$KEY" --body /tmp/drill-new.bin \
     --checksum-algorithm SHA256 --metadata sha256=changed
   $PY -m ebook_indexer restore --config ../config.yaml --to "$BEFORE"           # dry run
   ```

   The plan must include a `copy-forward books/_restore-drill/drill.bin <version>` line
   for the drill key. Real keys appear in the plan only if they changed since
   `$BEFORE`, which should be none. Check that no line says `delete-marker`
   for a real book and that there is no manifest warning. Then:

   ```bash
   $PY -m ebook_indexer restore --config ../config.yaml --to "$BEFORE" --apply
   aws s3api head-object --bucket "$BOOKS" --key "$KEY" --query '[Metadata.sha256,StorageClass,ContentLength]' --output text
   echo "$SHA"
   # GetObjectAttributes is not in lit-publisher's policy; run this one check as admin.
   AWS_PROFILE=lit-admin aws s3api get-object-attributes --bucket "$BOOKS" --key "$KEY" --object-attributes Checksum ObjectParts
   ```

   Check all of these: the metadata sha256 equals `$SHA`; `StorageClass` is
   `INTELLIGENT_TIERING` (head-object omits the field for STANDARD, so a blank
   or `None` there is a failure); `ContentLength` is `9437184`; and
   `get-object-attributes` shows a `ChecksumSHA256` value (a multipart copy
   shows an `ObjectParts` block with more than one part). Then clean up the current version. The
   drill key is not in the manifest, so `remove` would not find it; use
   `delete-object` without a version id (this adds a delete marker, and the old
   versions stay locked for 30 days):

   ```bash
   aws s3api delete-object --bucket "$BOOKS" --key "$KEY"
   rm /tmp/drill-orig.bin /tmp/drill-new.bin
   ```
7. **Delete the local bundle folders: needs Jay's explicit OK.** Do not run
   this step on a general "go ahead" from earlier. Ask first, naming the
   folders. Preconditions, all of them: the S3 parity re-check (item 3) showed
   `uploaded: 0`, `mismatched_reuploaded: 0` and `matched` equal to the manifest
   entry count; `verify-migration` printed `catalogues match`; the site shows
   the full library; and the restore drill passed.

   - Delete: the bundle folders under `~/projects/ebooks` (the library files
     that were uploaded).
   - Keep: `~/projects/ebooks/.claude/` and `~/projects/ebooks/.playwright-mcp/`,
     the inbox directory (`inbox_root`), `config.yaml`, `metadata/`, and
     everything in the repo.

   List what would go before removing anything (`ls -la ~/projects/ebooks`), and
   remove folder by folder, not with a glob over the directory.

   After this, unset or comment out `library_root` in `config.yaml`; it is only
   for `migrate` and `verify-migration`.

## 7. Day-to-day

Everything runs as `lit-publisher`.

**Add books.** Drop the bundle folders into the inbox (`inbox_root` in
`config.yaml`), then:

```bash
AWS_PROFILE=lit-publisher scripts/publish-new.sh
```

It runs `ingest` (uploads to S3, records the manifest, empties the inbox only
after the manifest is saved), `index`, `publish`, the new-books notification
and `scripts/backup.sh`. If `ingest` reports a `likely replacement`, check it
and use `remove` for the old copy.

**Remove a book.** Use the book id or its `rel_path` from the manifest:

```bash
cd indexer
AWS_PROFILE=lit-publisher .venv/bin/python -m ebook_indexer remove --config ../config.yaml <book-id-or-rel-path>
AWS_PROFILE=lit-publisher ../scripts/publish-new.sh
```

`remove` deletes only the current object, which leaves a delete marker, and
drops the entry from the manifest. It never deletes a version. The old version is
recoverable for 30 days. If it reports `manifest conflict`, the S3 delete may
already have happened; re-run it.

**Roll back to a point in time.** Dry run first, then apply, then republish:

```bash
cd indexer
AWS_PROFILE=lit-publisher .venv/bin/python -m ebook_indexer restore --config ../config.yaml --to 2026-12-01T09:00:00Z
AWS_PROFILE=lit-publisher .venv/bin/python -m ebook_indexer restore --config ../config.yaml --to 2026-12-01T09:00:00Z --apply
AWS_PROFILE=lit-publisher ../scripts/publish-new.sh
```

`--to` must carry a timezone. A `delete-marker` line for
`manifest/library.json` and the warning "this plan hides the manifest" mean the
time is before the library existed: do not apply. Restore only reaches
versions that still exist (30 days for the books bucket).

**Admin-only work.** `cdk deploy`, `scripts/deploy-web.sh` and enabling or
changing Object Lock need admin credentials (step 4), not `lit-publisher`.
