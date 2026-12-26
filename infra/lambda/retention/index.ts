import {
  GetObjectRetentionCommand, ListObjectVersionsCommand, PutObjectRetentionCommand, S3Client,
} from "@aws-sdk/client-s3";
import { logEvent } from "../shared/log";
import { planExtensions, type VersionInfo } from "./extend";

export interface Target { bucket: string; prefixes: string[] }
export interface BucketResult { scanned: number; extended: number; skippedMarkers: number; lockEnabled: boolean }
type Client = { send: S3Client["send"] };

function isLockNotConfigured(e: unknown): boolean {
  const err = e as { name?: string; message?: string };
  if (err.name === "ObjectLockConfigurationNotFoundError") return true;
  return err.name === "InvalidRequest" && /object lock/i.test(err.message ?? "");
}

function isNoRetention(e: unknown): boolean {
  return (e as { name?: string }).name === "NoSuchObjectLockConfiguration";
}

/** Extends every current version in one bucket (restricted to prefixes, or all if none). */
export async function extendBucket(s3: Client, target: Target, now: Date): Promise<BucketResult> {
  const result: BucketResult = { scanned: 0, extended: 0, skippedMarkers: 0, lockEnabled: true };
  const prefixes: Array<string | undefined> = target.prefixes.length ? target.prefixes : [undefined];
  try {
    for (const prefix of prefixes) {
      let keyMarker: string | undefined;
      let versionMarker: string | undefined;
      do {
        const page = await s3.send(new ListObjectVersionsCommand({
          Bucket: target.bucket, Prefix: prefix, KeyMarker: keyMarker, VersionIdMarker: versionMarker,
        }));
        result.skippedMarkers += (page.DeleteMarkers ?? []).filter((m) => m.IsLatest).length;
        const versions: VersionInfo[] = [];
        for (const v of page.Versions ?? []) {
          if (!v.IsLatest || !v.Key || !v.VersionId) continue;
          result.scanned++;
          let RetainUntil: Date | undefined;
          try {
            const r = await s3.send(new GetObjectRetentionCommand({
              Bucket: target.bucket, Key: v.Key, VersionId: v.VersionId,
            }));
            RetainUntil = r.Retention?.RetainUntilDate;
          } catch (e) {
            if (!isNoRetention(e)) throw e;
          }
          versions.push({ Key: v.Key, VersionId: v.VersionId, IsLatest: true, RetainUntil });
        }
        for (const p of planExtensions(versions, now)) {
          await s3.send(new PutObjectRetentionCommand({
            Bucket: target.bucket, Key: p.Key, VersionId: p.VersionId,
            Retention: { Mode: "COMPLIANCE", RetainUntilDate: p.RetainUntil },
          }));
          result.extended++;
        }
        keyMarker = page.IsTruncated ? page.NextKeyMarker : undefined;
        versionMarker = page.IsTruncated ? page.NextVersionIdMarker : undefined;
      } while (keyMarker !== undefined || versionMarker !== undefined);
    }
  } catch (e) {
    if (!isLockNotConfigured(e)) throw e;
    // Object Lock is switched on by hand after deploy; earlier runs are expected to land here.
    console.log(`object lock not enabled on ${target.bucket}; skipping`);
    result.lockEnabled = false;
  }
  return result;
}

const s3 = new S3Client({});

// Errors other than "lock not configured" propagate so the Errors alarm fires.
export async function handler(): Promise<{ ok: true }> {
  const raw = process.env.TARGETS;
  if (!raw) throw new Error("TARGETS is not set");
  const targets = JSON.parse(raw) as Target[];
  const now = new Date();
  for (const t of targets) {
    const r = await extendBucket(s3, t, now);
    logEvent("retention.bucket", {
      bucket: t.bucket, scanned: r.scanned, extended: r.extended, skippedMarkers: r.skippedMarkers,
      lockEnabled: r.lockEnabled,
    });
  }
  return { ok: true };
}
