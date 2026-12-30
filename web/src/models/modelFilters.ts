import type { ModelItem } from "../catalog/types";

export const MODEL_FACETS = ["creator", "collection", "source", "type", "scale"] as const;
export type ModelFacet = (typeof MODEL_FACETS)[number];
export type ModelFilters = Record<ModelFacet, Set<string>>;
export type ModelSort = "added" | "title";

export function emptyModelFilters(): ModelFilters {
  return { creator: new Set(), collection: new Set(), source: new Set(), type: new Set(), scale: new Set() };
}

// The catalogue is typed, but it is data: a hand-edited override can still put a number where a
// string belongs. Everything compared or lower-cased goes through text() first.
function text(v: unknown): string {
  return v === null || v === undefined ? "" : String(v);
}

// A missing value (no creator, unknown scale…) is null, never a facet option.
function facetValue(item: ModelItem, facet: ModelFacet): string | null {
  const raw = (() => {
    switch (facet) {
      case "creator": return item.authors[0];
      case "collection": return item.bundle;
      case "source": return item.model.source;
      case "type": return item.model.type;
      case "scale": return item.model.scale;
    }
  })();
  return text(raw) || null;
}

export function applyModelFilters(items: ModelItem[], filters: ModelFilters): ModelItem[] {
  return items.filter((item) => MODEL_FACETS.every((facet) => {
    const selected = filters[facet];
    if (selected.size === 0) return true;
    const value = facetValue(item, facet);
    return value !== null && selected.has(value);
  }));
}

// Each facet's counts ignore that facet's own selection, so ticking one value still shows
// its siblings (as the book facets do). Selected values that no longer match stay listed at 0.
export function modelFacetCounts(
  items: ModelItem[], filters: ModelFilters,
): Record<ModelFacet, Array<{ value: string; count: number }>> {
  const out = {} as Record<ModelFacet, Array<{ value: string; count: number }>>;
  for (const facet of MODEL_FACETS) {
    const pool = applyModelFilters(items, { ...filters, [facet]: new Set<string>() });
    const counts = new Map<string, number>();
    for (const item of pool) {
      const v = facetValue(item, facet);
      if (v !== null) counts.set(v, (counts.get(v) ?? 0) + 1);
    }
    for (const v of filters[facet]) if (!counts.has(v)) counts.set(v, 0);
    out[facet] = [...counts].map(([value, count]) => ({ value, count }))
      .sort((a, b) => b.count - a.count || a.value.localeCompare(b.value));
  }
  return out;
}

export function searchModels(items: ModelItem[], query: string): ModelItem[] {
  const q = query.trim().toLowerCase();
  if (!q) return items;
  return items.filter((i) => [i.title, i.authors[0], i.bundle].some((s) => text(s).toLowerCase().includes(q)));
}

export function sortModels(items: ModelItem[], sort: ModelSort = "added"): ModelItem[] {
  const copy = [...items];
  if (sort === "title") return copy.sort((a, b) => text(a.title).localeCompare(text(b.title)) || text(a.id).localeCompare(text(b.id)));
  return copy.sort((a, b) => text(b.addedAt).localeCompare(text(a.addedAt)) || text(a.id).localeCompare(text(b.id)));
}
