import { formatSize } from "../catalog/search";
import type { ModelItem } from "../catalog/types";

interface Props { model: ModelItem; onOpen: (model: ModelItem) => void }

// Reuses the book card's `.card` shell (the grid window measures `.card`). The preview is the
// point of the card: it gets the whole cover area, or a neutral block carrying the title.
export default function ModelCard({ model, onOpen }: Props) {
  const creator = model.authors[0];
  return (
    <button className="card model-card" onClick={() => onOpen(model)}>
      <span className="cover">
        {model.coverUrl
          ? <img src={model.coverUrl} alt="" loading="lazy" />
          : <span className="model-placeholder">{model.title}</span>}
      </span>
      <span className="meta">
        <span className="title">{model.title}</span>
        <span className="authors">{creator ?? ""}</span>
        <span className="authors">{model.bundle}</span>
        <span className="authors">{model.formats[0] ? formatSize(model.formats[0].size) : ""}</span>
      </span>
    </button>
  );
}
