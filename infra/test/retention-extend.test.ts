import { describe, expect, it, vi } from "vitest";
import { planExtensions } from "../lambda/retention/extend";
import { extendBucket } from "../lambda/retention/index";

const DAY = 86_400_000;
const now = new Date("2026-12-26T00:00:00Z");
const plus = (d: number) => new Date(now.getTime() + d * DAY);

describe("planExtensions", () => {
  it("extends a latest version with no retention", () => {
    const out = planExtensions([{ Key: "books/a.epub", VersionId: "v1", IsLatest: true }], now);
    expect(out).toEqual([{ Key: "books/a.epub", VersionId: "v1", RetainUntil: plus(37) }]);
  });

  it("skips a version already locked beyond 30 days", () => {
    const out = planExtensions([{ Key: "k", VersionId: "v1", IsLatest: true, RetainUntil: plus(31) }], now);
    expect(out).toEqual([]);
  });

  it("extends a version whose lock ends within 30 days", () => {
    const out = planExtensions([{ Key: "k", VersionId: "v1", IsLatest: true, RetainUntil: plus(29) }], now);
    expect(out).toHaveLength(1);
  });

  it("never extends non-latest versions", () => {
    const out = planExtensions([{ Key: "k", VersionId: "v0", IsLatest: false }], now);
    expect(out).toEqual([]);
  });

  it("sets retain-until to exactly now+37d", () => {
    const [p] = planExtensions([{ Key: "k", VersionId: "v1", IsLatest: true, RetainUntil: plus(1) }], now);
    expect(p.RetainUntil.getTime()).toBe(now.getTime() + 37 * DAY);
  });
});

function fakeS3(handlers: Record<string, (input: any) => unknown>) {
  const calls: Array<{ name: string; input: any }> = [];
  const send = vi.fn(async (cmd: any) => {
    const name = cmd.constructor.name;
    calls.push({ name, input: cmd.input });
    const h = handlers[name];
    if (!h) throw new Error(`unexpected ${name}`);
    return h(cmd.input);
  });
  return { s3: { send } as never, calls };
}

const lockOn = { GetObjectLockConfigurationCommand: () => ({ ObjectLockConfiguration: { ObjectLockEnabled: "Enabled" } }) };
const named = (name: string, message = name) => Object.assign(new Error(message), { name });

describe("extendBucket", () => {
  it("pages versions, skips markers and non-latest, puts COMPLIANCE retention", async () => {
    const { s3, calls } = fakeS3({
      ...lockOn,
      ListObjectVersionsCommand: (i) => i.KeyMarker === undefined
        ? { Versions: [{ Key: "books/a", VersionId: "1", IsLatest: true }, { Key: "books/a", VersionId: "0", IsLatest: false }],
            DeleteMarkers: [{ Key: "books/gone", VersionId: "m", IsLatest: true }],
            IsTruncated: true, NextKeyMarker: "books/a", NextVersionIdMarker: "1" }
        : { Versions: [{ Key: "books/b", VersionId: "2", IsLatest: true }], IsTruncated: false },
      GetObjectRetentionCommand: (i) => {
        if (i.Key === "books/b") return { Retention: { RetainUntilDate: plus(40) } };
        throw named("NoSuchObjectLockConfiguration");
      },
      PutObjectRetentionCommand: () => ({}),
    });
    const r = await extendBucket(s3, { bucket: "B", prefixes: ["books/"] }, now);
    expect(r).toEqual({ scanned: 2, extended: 1, skippedMarkers: 1, failed: 0, notChecked: 0, lockEnabled: true, listingIncomplete: false });
    const puts = calls.filter((c) => c.name === "PutObjectRetentionCommand");
    expect(puts).toHaveLength(1);
    expect(puts[0].input).toMatchObject({ Bucket: "B", Key: "books/a", VersionId: "1",
      Retention: { Mode: "COMPLIANCE", RetainUntilDate: plus(37) } });
    const lists = calls.filter((c) => c.name === "ListObjectVersionsCommand");
    expect(lists[1].input.KeyMarker).toBe("books/a");
    expect(lists[0].input.Prefix).toBe("books/");
  });

  it("lists the whole bucket when prefixes is empty", async () => {
    const { s3, calls } = fakeS3({ ...lockOn, ListObjectVersionsCommand: () => ({ Versions: [] }) });
    await extendBucket(s3, { bucket: "B", prefixes: [] }, now);
    expect(calls).toHaveLength(2);
    expect(calls[1].input.Prefix).toBeUndefined();
  });

  it.each([
    ["not configured error", () => { throw named("ObjectLockConfigurationNotFoundError"); }],
    ["not Enabled", () => ({ ObjectLockConfiguration: {} })],
  ])("skips the bucket when Object Lock is off (%s)", async (_n, h) => {
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const { s3, calls } = fakeS3({ GetObjectLockConfigurationCommand: h });
    const r = await extendBucket(s3, { bucket: "B", prefixes: [] }, now);
    expect(r.lockEnabled).toBe(false);
    expect(calls.map((c) => c.name)).toEqual(["GetObjectLockConfigurationCommand"]);
    expect(log.mock.calls.some((c) => String(c[0]).includes("object lock not enabled on B; skipping"))).toBe(true);
    log.mockRestore();
  });

  it("limits concurrency to 16", async () => {
    let inflight = 0, peak = 0;
    const Versions = Array.from({ length: 50 }, (_, i) => ({ Key: `k${i}`, VersionId: "1", IsLatest: true }));
    const { s3 } = fakeS3({
      ...lockOn,
      ListObjectVersionsCommand: () => ({ Versions }),
      GetObjectRetentionCommand: async () => {
        inflight++; peak = Math.max(peak, inflight);
        await new Promise((r) => setTimeout(r, 2));
        inflight--;
        return { Retention: { RetainUntilDate: plus(40) } };
      },
    });
    const r = await extendBucket(s3, { bucket: "B", prefixes: [] }, now);
    expect(r.scanned).toBe(50);
    expect(peak).toBeLessThanOrEqual(16);
    expect(peak).toBeGreaterThan(1);
  });

  it("counts a per-object failure and continues", async () => {
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const { s3 } = fakeS3({
      ...lockOn,
      ListObjectVersionsCommand: () => ({ Versions: [
        { Key: "bad", VersionId: "1", IsLatest: true }, { Key: "ok", VersionId: "1", IsLatest: true }] }),
      GetObjectRetentionCommand: (i) => { if (i.Key === "bad") throw named("InternalError"); throw named("NoSuchObjectLockConfiguration"); },
      PutObjectRetentionCommand: () => ({}),
    });
    const r = await extendBucket(s3, { bucket: "B", prefixes: [] }, now);
    expect(r).toMatchObject({ failed: 1, extended: 1 });
    log.mockRestore();
  });

  it("rethrows unrelated errors", async () => {
    const { s3 } = fakeS3({ ...lockOn, ListObjectVersionsCommand: () => { throw named("AccessDenied"); } });
    await expect(extendBucket(s3, { bucket: "B", prefixes: [] }, now)).rejects.toThrow("AccessDenied");
  });
});
