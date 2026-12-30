import { useCallback, useDeferredValue, useEffect, useMemo, useState } from "react";
import { requestDownload, startDownload } from "../catalog/download";
import { useLibraryData } from "../catalog/LibraryDataProvider";
import FacetGroup from "../components/FacetGroup";
import Toast from "../components/Toast";
import { useGridWindow } from "../components/useGridWindow";
import ModelCard from "./ModelCard";
import ModelDetail from "./ModelDetail";
import {
  MODEL_FACETS, applyModelFilters, emptyModelFilters, modelFacetCounts, searchModels, sortModels,
  type ModelFacet, type ModelFilters, type ModelSort,
} from "./modelFilters";

interface Props {
  apiUrl: string;
  getIdToken: () => Promise<string>;
  fetchFn?: typeof fetch;
  isAdmin?: boolean;
}

const FACET_TITLES: Record<ModelFacet, string> = {
  creator: "Creator", collection: "Collection", source: "Source", type: "Type", scale: "Scale",
};

export default function ModelsView({ apiUrl, getIdToken, fetchFn = fetch }: Props) {
  const { models, loadError } = useLibraryData();
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState<ModelFilters>(emptyModelFilters);
  const [sort, setSort] = useState<ModelSort>("added");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [toast, setToast] = useState<string>();
  const deferredQuery = useDeferredValue(query);

  const all = models ?? [];
  const facets = useMemo(() => modelFacetCounts(all, filters), [models, filters]); // eslint-disable-line react-hooks/exhaustive-deps
  const visible = useMemo(
    () => sortModels(searchModels(applyModelFilters(all, filters), deferredQuery), sort),
    [models, filters, deferredQuery, sort], // eslint-disable-line react-hooks/exhaustive-deps
  );
  const selected = useMemo(() => all.find((m) => m.id === selectedId) ?? null, [models, selectedId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => { window.scrollTo(0, 0); }, [deferredQuery, sort, filters]);

  const { wrapperRef, gridRef, range } = useGridWindow(visible.length);
  const windowed = range ? visible.slice(range.startIndex, range.endIndex) : visible;

  const toggle = useCallback((facet: ModelFacet, value: string) => {
    setFilters((f) => {
      const next = new Set(f[facet]);
      next.has(value) ? next.delete(value) : next.add(value);
      return { ...f, [facet]: next };
    });
  }, []);

  const download = useCallback(async (id: string) => {
    try {
      const token = await getIdToken();
      const ticket = await requestDownload(apiUrl, token, id, "zip", fetchFn);
      startDownload(ticket.url);
    } catch (e) {
      setToast((e as Error).message);
    }
  }, [apiUrl, getIdToken, fetchFn]);
  const dismissToast = useCallback(() => setToast(undefined), []);

  if (loadError) return <div className="error" role="alert" style={{ margin: "2rem" }}>{loadError}</div>;
  if (!models) return <p className="empty">Loading the library…</p>;

  return (
    <div className="library models-view">
      <aside className="sidebar">
        {MODEL_FACETS.map((facet) => (
          <FacetGroup key={facet} title={FACET_TITLES[facet]} options={facets[facet]}
            selected={filters[facet]} onToggle={(v) => toggle(facet, v)} />
        ))}
      </aside>
      <section>
        <div className="toolbar">
          <input type="search" placeholder="Search titles, creators, collections…" value={query}
            onChange={(e) => setQuery(e.target.value)} aria-label="Search" />
          <select value={sort} onChange={(e) => setSort(e.target.value as ModelSort)} aria-label="Sort by">
            <option value="added">Recently added</option>
            <option value="title">Title</option>
          </select>
          <span className="count">{visible.length} {visible.length === 1 ? "model" : "models"}</span>
        </div>
        {visible.length === 0 ? (
          <p className="empty">{models.length === 0 ? "No models yet." : "No models match."}</p>
        ) : (
          <div ref={wrapperRef}>
            {range && range.topSpacer > 0 && <div style={{ height: range.topSpacer }} />}
            <div className="grid model-grid" ref={gridRef}>
              {windowed.map((m) => <ModelCard key={m.id} model={m} onOpen={(m) => setSelectedId(m.id)} />)}
            </div>
            {range && range.bottomSpacer > 0 && <div style={{ height: range.bottomSpacer }} />}
          </div>
        )}
      </section>
      <ModelDetail model={selected} onClose={() => setSelectedId(null)} onDownload={download} />
      <Toast message={toast} variant="error" onDismiss={dismissToast} />
    </div>
  );
}
