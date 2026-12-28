import {
  GetObjectLockConfigurationCommand, GetObjectRetentionCommand, ListObjectVersionsCommand, PutObjectRetentionCommand, S3Client,
} from "@aws-sdk/client-s3";
import { logEvent } from "../shared/log";
import { planExtensions } from "./extend";

export interface Target { bucket: string; prefixes: string[] }
export interface BucketResult {
  scanned: number; extended: number; skippedMarkers: number; failed: number; notChecked: number; lockEnabled: boolean; listingIncomplete: boolean;
}
export interface RunContext { getRemainingTimeInMillis(): number }
type Client = { send: S3Client["send"] };

export const CONCURRENCY = 16;
export const MIN_REMAINING_MS = 60_000;

function errName(e: unknown): string | undefined { return (e as { name?: string }).name; }

/** Runs fn over items with at most `limit` in flight. fn must not throw. */
async function pool<T>(items: T[], limit: number, fn: (item: T) => Promise<void>): Promise<void> {
  let next = 0;
  const worker = async () => { while (next < items.length) await fn(items[next++]); };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
}

async function lockEnabled(s3: Client, bucket: string): Promise<boolean> {
  try {
    const r = await s3.send(new GetObjectLockConfigurationCommand({ Bucket: bucket }));
    return r.ObjectLockConfiguration?.ObjectLockEnabled === "Enabled";
  } catch (e) {
    if (errName(e) === "ObjectLockConfigurationNotFoundError") return false;
    throw e;
  }
}

/** Extends every current version in one bucket (restricted to prefixes, or all if none). */
export async function extendBucket(
  s3: Client, target: Target, now: Date, ctx: RunContext = { getRemainingTimeInMillis: () => Infinity },
): Promise<BucketResult> {
  const result: BucketResult = { scanned: 0, extended: 0, skippedMarkers: 0, failed: 0, notChecked: 0, lockEnabled: true, listingIncomplete: false };
  if (!(await lockEnabled(s3, target.bucket))) {
    // Object Lock is switched on by hand after deploy; earlier runs are expected to land here.
    console.log(`object lock not enabled on ${target.bucket}; skipping`);
    result.lockEnabled = false;
    return result;
  }
  const outOfTime = () => ctx.getRemainingTimeInMillis() < MIN_REMAINING_MS;
  const prefixes: Array<string | undefined> = target.prefixes.length ? target.prefixes : [undefined];
  for (const prefix of prefixes) {
    let keyMarker: string | undefined;
    let versionMarker: string | undefined;
    do {
      if (outOfTime()) { result.listingIncomplete = true; return result; }
      const page = await s3.send(new ListObjectVersionsCommand({
        Bucket: target.bucket, Prefix: prefix, KeyMarker: keyMarker, VersionIdMarker: versionMarker,
      }));
      result.skippedMarkers += (page.DeleteMarkers ?? []).filter((m) => m.IsLatest).length;
      const latest = (page.Versions ?? []).filter((v) => v.IsLatest && v.Key && v.VersionId);
      await pool(latest, CONCURRENCY, async (v) => {
        if (outOfTime()) { result.notChecked++; return; }
        result.scanned++;
        try {
          let RetainUntil: Date | undefined;
          try {
            const r = await s3.send(new GetObjectRetentionCommand({
              Bucket: target.bucket, Key: v.Key, VersionId: v.VersionId,
            }));
            RetainUntil = r.Retention?.RetainUntilDate;
          } catch (e) {
            if (errName(e) !== "NoSuchObjectLockConfiguration") throw e;
          }
          const [p] = planExtensions([{ Key: v.Key!, VersionId: v.VersionId!, IsLatest: true, RetainUntil }], now);
          if (!p) return;
          await s3.send(new PutObjectRetentionCommand({
            Bucket: target.bucket, Key: p.Key, VersionId: p.VersionId,
            Retention: { Mode: "COMPLIANCE", RetainUntilDate: p.RetainUntil },
          }));
          result.extended++;
        } catch (e) {
          result.failed++;
          logEvent("retention.object_failed", { bucket: target.bucket, key: v.Key, error: String((e as Error).message ?? e) });
        }
      });
      keyMarker = page.IsTruncated ? page.NextKeyMarker : undefined;
      versionMarker = page.IsTruncated ? page.NextVersionIdMarker : undefined;
    } while (keyMarker !== undefined || versionMarker !== undefined);
  }
  return result;
}

const s3 = new S3Client({});

// Per-object and per-bucket failures are counted and the run continues; it throws at the
// end if anything failed or time ran out, so the Errors alarm still fires.
// Lambda calls handlers as (event, context, callback), so the client must not be a parameter
// of the exported handler; makeHandler injects it for tests.
export function makeHandler(client: Client) {
  return async function handler(
    _event?: unknown, ctx: RunContext = { getRemainingTimeInMillis: () => Infinity },
  ): Promise<{ ok: true }> {
    const raw = process.env.TARGETS;
    if (!raw) throw new Error("TARGETS is not set");
    const targets = JSON.parse(raw) as Target[];
    const now = new Date();
    let failed = 0;
    let notChecked = 0;
    let deadline = false;
    let incomplete = false;
    for (const t of targets) {
      if (ctx.getRemainingTimeInMillis() < MIN_REMAINING_MS) {
        deadline = true;
        console.log(`deadline reached; bucket ${t.bucket} not started`);
        failed++;
        continue;
      }
      try {
        const r = await extendBucket(client, t, now, ctx);
        logEvent("retention.bucket", {
          bucket: t.bucket, scanned: r.scanned, extended: r.extended, skippedMarkers: r.skippedMarkers,
          failed: r.failed, notChecked: r.notChecked, lockEnabled: r.lockEnabled,
        });
        failed += r.failed;
        notChecked += r.notChecked;
        if (r.listingIncomplete) incomplete = true;
        if (r.notChecked > 0 || r.listingIncomplete) deadline = true;
      } catch (e) {
        failed++;
        logEvent("retention.bucket_failed", { bucket: t.bucket, error: String((e as Error).message ?? e) });
      }
    }
    if (deadline) {
      console.log(`deadline reached; ${notChecked} objects not checked${incomplete ? " (listing incomplete)" : ""}`);
    }
    if (failed > 0 || deadline) {
      throw new Error(`retention incomplete: ${failed} failures${deadline ? ", deadline reached" : ""}`);
    }
    return { ok: true };
  };
}

export const handler = makeHandler(s3);
