import { describe, expect, it } from "vitest";
import { FIXTURE } from "./fixtures";
import { MODEL_FACETS, applyModelFilters, emptyModelFilters, modelFacetCounts, searchModels, sortModels } from "./modelFilters";

describe("modelFilters", () => {
  it("lists the facets", () => {
    expect(MODEL_FACETS).toEqual(["creator", "collection", "source", "type", "scale"]);
  });

  it("omits nulls from facets", () => {
    const f = modelFacetCounts(FIXTURE, emptyModelFilters());
    expect(f.creator.map((o) => o.value).sort()).toEqual(["Amy", "Zed"]);
    expect(f.source).toEqual([{ value: "Patreon", count: 1 }]);
    expect(f.scale).toEqual([{ value: "28mm", count: 1 }]);
    expect(f.type.map((o) => o.value).sort()).toEqual(["Miniatures", "Terrain"]);
    expect(f.collection).toEqual([{ value: "Pack A", count: 2 }, { value: "Pack B", count: 1 }]);
  });

  it("filters by facet, and a facet's counts ignore its own selection", () => {
    const filters = { ...emptyModelFilters(), collection: new Set(["Pack A"]) };
    expect(applyModelFilters(FIXTURE, filters).map((m) => m.id)).toEqual(["a", "c"]);
    expect(modelFacetCounts(FIXTURE, filters).collection).toHaveLength(2);
    expect(modelFacetCounts(FIXTURE, filters).type).toEqual([{ value: "Miniatures", count: 1 }]);
  });

  it("does not match a null value against a selected facet", () => {
    const filters = { ...emptyModelFilters(), source: new Set(["Patreon"]) };
    expect(applyModelFilters(FIXTURE, filters).map((m) => m.id)).toEqual(["a"]);
  });

  it("searches title, creator and collection case-insensitively", () => {
    expect(searchModels(FIXTURE, "DRAG").map((m) => m.id)).toEqual(["a"]);
    expect(searchModels(FIXTURE, "amy").map((m) => m.id)).toEqual(["b"]);
    expect(searchModels(FIXTURE, "pack a").map((m) => m.id)).toEqual(["a", "c"]);
    expect(searchModels(FIXTURE, "  ")).toHaveLength(3);
  });

  it("sorts newest first by default, or by title", () => {
    expect(sortModels(FIXTURE).map((m) => m.id)).toEqual(["a", "b", "c"]);
    expect(sortModels(FIXTURE, "title").map((m) => m.title)).toEqual(["Barrel", "Castle Wall", "Dragon"]);
  });
});
