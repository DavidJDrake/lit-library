import type { ModelItem } from "../catalog/types";

export function model(over: Partial<ModelItem> & { id: string; title: string }): ModelItem {
  return {
    authors: [], description: null, category: "", subjects: [], publisher: null, bundle: "Pack A", year: null,
    formats: [{ type: "zip", size: 5 * 1048576, s3Key: `models/Pack A/${over.id}.zip` }],
    coverUrl: null, addedAt: "2026-01-01", kind: "model",
    model: { source: null, scale: null, supported: null, type: null, partCount: null, fileTypes: [] },
    ...over,
  };
}

export const FIXTURE: ModelItem[] = [
  model({ id: "a", title: "Dragon", authors: ["Zed"], bundle: "Pack A", addedAt: "2026-03-01",
    model: { source: "Patreon", scale: "28mm", supported: true, type: "Miniatures", partCount: 4, fileTypes: ["stl"] } }),
  model({ id: "b", title: "Castle Wall", authors: ["Amy"], bundle: "Pack B", addedAt: "2026-02-01",
    model: { source: null, scale: null, supported: null, type: "Terrain", partCount: null, fileTypes: [] } }),
  model({ id: "c", title: "Barrel", bundle: "Pack A", addedAt: "2026-01-01" }),
];
