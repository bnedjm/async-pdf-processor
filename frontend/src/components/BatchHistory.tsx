import { useCallback, useEffect, useState } from "react";

import { ApiError, type ApiClient } from "../api/client";
import type { BatchList, BatchSummary } from "../api/types";
import { BATCH_LABEL, timeAgo } from "../lib/format";

interface Props {
  api: ApiClient;
  current: string | null;
  /** Changes when a batch is added or removed, to reload the list. */
  version: number;
  onOpen: (batchId: string | null) => void;
}

export function BatchHistory({ api, current, version, onOpen }: Props) {
  const [items, setItems] = useState<BatchSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const apply = useCallback((page: BatchList, append: boolean) => {
    setItems((existing) => (append ? [...existing, ...page.items] : page.items));
    setCursor(page.next_cursor);
    setError(null);
  }, []);
  const fail = useCallback((caught: unknown) => {
    setError(caught instanceof ApiError ? caught.message : "Your uploads could not be loaded.");
  }, []);

  useEffect(() => {
    let cancelled = false;
    api
      .batches()
      .then((page) => {
        if (!cancelled) apply(page, false);
      })
      .catch((caught: unknown) => {
        if (!cancelled) fail(caught);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [api, version, apply, fail]);

  async function loadOlder(after: string): Promise<void> {
    setLoading(true);
    try {
      apply(await api.batches(after), true);
    } catch (caught) {
      fail(caught);
    } finally {
      setLoading(false);
    }
  }

  return (
    <nav className="history" aria-label="Your uploads">
      <button
        type="button"
        className={current === null ? "history-new current" : "history-new"}
        aria-current={current === null ? "page" : undefined}
        onClick={() => {
          onOpen(null);
        }}
      >
        New upload
      </button>
      <h2 className="history-title">Your uploads</h2>
      {error && <p className="error">{error}</p>}
      {!loading && items.length === 0 && !error && (
        <p className="muted">Nothing yet. Uploads are kept for 24 hours.</p>
      )}
      <ol>
        {items.map((batch) => (
          <li key={batch.batch_id}>
            <a
              href={`#/batches/${batch.batch_id}`}
              aria-current={current === batch.batch_id ? "page" : undefined}
            >
              <span className="history-count">
                {batch.document_count === 1 ? "1 file" : `${String(batch.document_count)} files`}
              </span>
              <span className="history-meta">
                {BATCH_LABEL[batch.status]}, {timeAgo(batch.created_at)}
              </span>
            </a>
          </li>
        ))}
      </ol>
      {cursor && (
        <button type="button" className="quiet" disabled={loading} onClick={() => void loadOlder(cursor)}>
          Show older uploads
        </button>
      )}
    </nav>
  );
}
