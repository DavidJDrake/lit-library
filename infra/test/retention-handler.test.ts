import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { handler } from "../lambda/retention/index";

const named = (name: string) => Object.assign(new Error(name), { name });
const lockOn = { ObjectLockConfiguration: { ObjectLockEnabled: "Enabled" } };
const ctx = (ms = 900_000) => ({ getRemainingTimeInMillis: () => ms });

function client(fn: (name: string, input: any) => unknown) {
  const calls: Array<{ name: string; input: any }> = [];
  const send = vi.fn(async (cmd: any) => {
    const name = cmd.constructor.name;
    calls.push({ name, input: cmd.input });
    return fn(name, cmd.input);
  });
  return { c: { send } as never, calls };
}

describe("handler", () => {
  beforeEach(() => { vi.spyOn(console, "log").mockImplementation(() => {}); });
  afterEach(() => { vi.restoreAllMocks(); delete process.env.TARGETS; });

  it("throws when TARGETS is missing", async () => {
    delete process.env.TARGETS;
    await expect(handler({}, ctx(), client(() => ({})).c)).rejects.toThrow("TARGETS is not set");
  });

  it("parses TARGETS and processes buckets in order", async () => {
    process.env.TARGETS = JSON.stringify([{ bucket: "books", prefixes: ["books/"] }, { bucket: "bk", prefixes: [] }]);
    const { c, calls } = client((n) => n === "GetObjectLockConfigurationCommand" ? lockOn : { Versions: [] });
    await expect(handler({}, ctx(), c)).resolves.toEqual({ ok: true });
    const lists = calls.filter((x) => x.name === "ListObjectVersionsCommand");
    expect(lists.map((l) => l.input.Bucket)).toEqual(["books", "bk"]);
    expect(lists[0].input.Prefix).toBe("books/");
  });

  it("with a per-object failure, continues to the next bucket then throws", async () => {
    process.env.TARGETS = JSON.stringify([{ bucket: "books", prefixes: [] }, { bucket: "bk", prefixes: [] }]);
    const { c, calls } = client((n, i) => {
      if (n === "GetObjectLockConfigurationCommand") return lockOn;
      if (n === "ListObjectVersionsCommand") return { Versions: [{ Key: "k", VersionId: "1", IsLatest: true }] };
      if (n === "GetObjectRetentionCommand") { if (i.Bucket === "books") throw named("InternalError"); throw named("NoSuchObjectLockConfiguration"); }
      return {};
    });
    await expect(handler({}, ctx(), c)).rejects.toThrow("1 failures");
    expect(calls.some((x) => x.name === "PutObjectRetentionCommand" && x.input.Bucket === "bk")).toBe(true);
  });

  it("a failing bucket does not stop the next one", async () => {
    process.env.TARGETS = JSON.stringify([{ bucket: "books", prefixes: [] }, { bucket: "bk", prefixes: [] }]);
    const { c, calls } = client((n, i) => {
      if (n === "GetObjectLockConfigurationCommand") { if (i.Bucket === "books") throw named("AccessDenied"); return lockOn; }
      return { Versions: [] };
    });
    await expect(handler({}, ctx(), c)).rejects.toThrow("1 failures");
    expect(calls.some((x) => x.name === "ListObjectVersionsCommand" && x.input.Bucket === "bk")).toBe(true);
  });

  it("stops and throws when under 60s remain", async () => {
    process.env.TARGETS = JSON.stringify([{ bucket: "books", prefixes: [] }]);
    const { c, calls } = client(() => ({}));
    await expect(handler({}, ctx(30_000), c)).rejects.toThrow("deadline reached");
    expect(calls).toHaveLength(0);
    expect(console.log).toHaveBeenCalledWith(expect.stringContaining("deadline reached"));
  });

  it("mid-bucket deadline logs objects not checked and throws", async () => {
    process.env.TARGETS = JSON.stringify([{ bucket: "books", prefixes: [] }]);
    let listed = false;
    // plenty of time until the first page has been listed, then out of time
    const timed = { getRemainingTimeInMillis: () => (listed ? 1_000 : 900_000) };
    const { c } = client((n) => {
      if (n === "GetObjectLockConfigurationCommand") return lockOn;
      listed = true;
      return { Versions: [{ Key: "a", VersionId: "1", IsLatest: true }, { Key: "b", VersionId: "1", IsLatest: true }] };
    });
    await expect(handler({}, timed, c)).rejects.toThrow("deadline reached");
    expect(console.log).toHaveBeenCalledWith("deadline reached; 2 objects not checked");
  });
});
