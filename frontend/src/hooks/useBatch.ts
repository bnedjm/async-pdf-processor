import { useEffect, useReducer } from "react";

import { ApiError, type ApiClient } from "../api/client";
import { subscribeBatch, type LiveMode } from "../api/events";
import type { BatchDetail, DocumentEvent, DocumentInfo } from "../api/types";
import { STATUS_LABEL } from "../lib/format";

export interface BatchState {
  batch: BatchDetail | null;
  mode: LiveMode;
  gone: boolean;
  error: string | null;
  /** The latest status change, for the ARIA live region. */
  announcement: string;
}

type Action =
  | { type: "reset" }
  | { type: "snapshot"; batch: BatchDetail }
  | { type: "event"; event: DocumentEvent }
  | { type: "document"; document: DocumentInfo }
  | { type: "mode"; mode: LiveMode }
  | { type: "gone" }
  | { type: "error"; message: string };

const initial: BatchState = { batch: null, mode: "connecting", gone: false, error: null, announcement: "" };

function reducer(state: BatchState, action: Action): BatchState {
  switch (action.type) {
    case "reset":
      return initial;
    case "snapshot":
      return { ...state, batch: action.batch, error: null };
    case "event": {
      if (!state.batch) return state;
      const { event } = action;
      let name = "";
      const documents = state.batch.documents.map((doc) => {
        if (doc.id !== event.id) return doc;
        name = doc.filename;
        return {
          ...doc,
          status: event.status,
          updated_at: event.updated_at ?? doc.updated_at,
          page_count: event.page_count ?? doc.page_count,
          summary_error: event.summary_error ?? doc.summary_error,
          error: event.error_code ? { code: event.error_code } : doc.error,
        };
      });
      const announcement = name ? `${name}: ${STATUS_LABEL[event.status]}` : state.announcement;
      return { ...state, batch: { ...state.batch, documents }, announcement };
    }
    case "document": {
      if (!state.batch) return state;
      const documents = state.batch.documents.map((doc) =>
        // Never let an older fetch overwrite a newer event.
        doc.id === action.document.id &&
        Date.parse(action.document.updated_at) >= Date.parse(doc.updated_at)
          ? action.document
          : doc,
      );
      return { ...state, batch: { ...state.batch, documents } };
    }
    case "mode":
      return { ...state, mode: action.mode };
    case "gone":
      return { ...state, gone: true, mode: "done" };
    case "error":
      return { ...state, error: action.message };
  }
}

/** Load a batch and keep it current (SSE, falling back to polling). */
export function useBatch(api: ApiClient, apiKey: string, batchId: string | null): BatchState {
  const [state, dispatch] = useReducer(reducer, initial);

  useEffect(() => {
    dispatch({ type: "reset" });
    if (!batchId) return undefined;
    // An event carries only the changed fields; at the stages that add content (pages
    // parsed, summary written, failure) fetch the document's full record.
    const refresh = (id: string): void => {
      api
        .document(id)
        .then((document) => {
          dispatch({ type: "document", document });
        })
        .catch(() => undefined); // the next event or the final snapshot catches up
    };
    return subscribeBatch(apiKey, batchId, {
      snapshot: (batch) => {
        dispatch({ type: "snapshot", batch });
      },
      document: (event) => {
        dispatch({ type: "event", event });
        if (event.status !== "queued" && event.status !== "parsing") refresh(event.id);
      },
      complete: (batch) => {
        dispatch({ type: "snapshot", batch });
      },
      deleted: () => {
        dispatch({ type: "gone" });
      },
      mode: (mode) => {
        dispatch({ type: "mode", mode });
      },
      error: (error: ApiError) => {
        dispatch({ type: "error", message: error.message });
      },
    });
  }, [api, apiKey, batchId]);

  return state;
}
