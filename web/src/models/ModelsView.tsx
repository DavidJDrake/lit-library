import { useLibraryData } from "../catalog/LibraryDataProvider";

interface Props {
  apiUrl: string;
  getIdToken: () => Promise<string>;
  fetchFn?: typeof fetch;
  isAdmin?: boolean;
}

// Placeholder: Task 7 replaces the body, keeping these props.
export default function ModelsView(_props: Props) {
  const { models, loadError } = useLibraryData();
  if (loadError) return <p className="empty">{loadError}</p>;
  return (
    <main className="models-view">
      <h2>Models</h2>
      <p>{models === null ? "Loading…" : `${models.length} ${models.length === 1 ? "model" : "models"}`}</p>
    </main>
  );
}
