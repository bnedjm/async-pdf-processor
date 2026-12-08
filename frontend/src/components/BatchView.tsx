import { useEffect, useId, useState } from "react";

import type { ApiClient } from "../api/client";
import type { LiveMode } from "../api/events";
import type { BatchStatus } from "../api/types";
import { useBatch } from "../hooks/useBatch";
import { BATCH_LABEL, timeAgo } from "../lib/format";
import { DocumentReader } from "./DocumentReader";
import { StatusBadge } from "./StatusBadge";

const MODE_TEXT: Record<LiveMode, string> = {
  connecting: "Connecting…",
  live: "Updating live",
  reconnecting: "Connection lost, reconnecting…",
  polling: "Checking for updates every few seconds",
  done: "",
};

interface Props {
  api: ApiClient;
  apiKey: string;
  batchId: string;
  onDeleted: () => void;
  /** The batch's overall status changed (the history list shows it). */
  onStatusChange?: (status: BatchStatus) => void;
}

export function BatchView({ api, apiKey, batchId, onDeleted, onStatusChange }: Props) {
  const { batch, mode, gone, error, announcement } = useBatch(api, apiKey, batchId);
  const status = batch?.status;
  useEffect(() => {
    if (status) onStatusChange?.(status);
  }, [status, onStatusChange]);
  const [selected, setSelected] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const headingId = useId();

  // The first document is open by default, so a single upload shows its result at once.
  // (App keys this component by batch id: a different batch starts fresh.)
  const documents = batch?.documents ?? [];
  const current = documents.find((d) => d.id === selected) ?? documents[0] ?? null;

  if (gone) {
    return (
      <section className="batch">
        <p className="muted">
          This batch no longer exists. It was deleted, or its 24-hour retention ended.
        </p>
      </section>
    );
  }
  if (!batch) {
    return (
      <section className="batch">
        <p className="muted">{error ?? "Loading…"}</p>
      </section>
    );
  }

  async function remove(): Promise<void> {
    if (!window.confirm("Delete this batch and all its results? This can't be undone.")) return;
    setDeleting(true);
    try {
      await api.deleteBatch(batchId);
      onDeleted();
    } finally {
      setDeleting(false);
    }
  }

  return (
    <section className="batch" aria-labelledby={headingId}>
      <header className="batch-head">
        <div>
          <h2 id={headingId}>
            {documents.length === 1 ? "1 file" : `${String(documents.length)} files`}
          </h2>
          <p className="batch-meta">
            {BATCH_LABEL[batch.status]}, uploaded {timeAgo(batch.created_at)}
            {MODE_TEXT[mode] && <span className="live-mode"> {MODE_TEXT[mode]}</span>}
          </p>
        </div>
        <button type="button" className="quiet" disabled={deleting} onClick={() => void remove()}>
          {deleting ? "Deleting…" : "Delete batch"}
        </button>
      </header>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}

      {documents.length > 1 && (
        <ul className="documents" aria-label="Files in this batch">
          {documents.map((doc) => (
            <li key={doc.id}>
              <button
                type="button"
                aria-current={current?.id === doc.id ? "true" : undefined}
                onClick={() => {
                  setSelected(doc.id);
                }}
              >
                <span className="documents-name">{doc.filename}</span>
                <StatusBadge status={doc.status} />
              </button>
            </li>
          ))}
        </ul>
      )}

      {current && <DocumentReader key={current.id} api={api} document={current} />}

      <p className="visually-hidden" aria-live="polite" role="status">
        {announcement}
      </p>
    </section>
  );
}
