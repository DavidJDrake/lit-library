import { useEffect, useRef, useState } from "react";
import { formatSize } from "../catalog/search";
import type { ModelItem } from "../catalog/types";

interface Props {
  model: ModelItem | null;
  onClose: () => void;
  onDownload: (id: string) => Promise<void>;
}

export default function ModelDetail({ model, onClose, onDownload }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setBusy(false);
    const el = ref.current;
    if (!el) return;
    if (model && !el.open) el.showModal();
    if (!model && el.open) el.close();
  }, [model?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!model) return <dialog ref={ref} className="detail" onClose={onClose} />;

  const { model: info } = model;
  const size = model.formats[0]?.size;
  const rows: Array<[string, string]> = [];
  const add = (label: string, value: string | null | undefined) => { if (value) rows.push([label, value]); };
  add("Creator", model.authors[0]);
  add("Collection", model.bundle);
  add("Source", info.source);
  add("Scale", info.scale);
  if (info.supported !== null) add("Supported", info.supported ? "Yes" : "No");
  add("Type", info.type);
  if (size !== undefined) add("Size", formatSize(size));
  if (info.partCount !== null) add("Part count", String(info.partCount));
  if (info.fileTypes.length > 0) add("File types", info.fileTypes.join(", "));

  async function download() {
    setBusy(true);
    try {
      await onDownload(model!.id);
    } finally {
      setBusy(false);
    }
  }

  return (
    <dialog ref={ref} className="detail" onClose={onClose}
      onClick={(e) => { if (e.target === ref.current) onClose(); }}>
      <button className="close" aria-label="Close" onClick={onClose}>×</button>
      <div className="detail-body model-detail-body">
        <div className="cover">{model.coverUrl && <img src={model.coverUrl} alt="" />}</div>
        <div>
          <h2>{model.title}</h2>
          <dl className="model-facts">
            {rows.map(([label, value]) => (
              <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
            ))}
          </dl>
          <div className="downloads">
            <button className="btn" disabled={busy} onClick={() => void download()}>Download</button>
          </div>
        </div>
      </div>
    </dialog>
  );
}
