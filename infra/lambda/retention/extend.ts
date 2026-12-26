const DAY_MS = 86_400_000;
/** A current version must stay locked at least this long... */
export const MIN_DAYS = 30;
/** ...and is extended to this, so a weekly run always leaves headroom. */
export const EXTEND_TO_DAYS = 37;

export interface VersionInfo {
  Key: string;
  VersionId: string;
  IsLatest: boolean;
  RetainUntil?: Date;
}
export interface Extension { Key: string; VersionId: string; RetainUntil: Date }

/** Pure: which current versions need their retain-until pushed out to now + 37 days. */
export function planExtensions(versions: VersionInfo[], now: Date): Extension[] {
  const floor = now.getTime() + MIN_DAYS * DAY_MS;
  const target = new Date(now.getTime() + EXTEND_TO_DAYS * DAY_MS);
  return versions
    .filter((v) => v.IsLatest && (!v.RetainUntil || v.RetainUntil.getTime() < floor))
    .map((v) => ({ Key: v.Key, VersionId: v.VersionId, RetainUntil: target }));
}
