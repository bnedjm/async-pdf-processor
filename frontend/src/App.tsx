import { useCallback, useEffect, useMemo, useState } from "react";

import { ApiClient, ApiError } from "./api/client";
import type { ParsersResponse } from "./api/types";
import { BatchHistory } from "./components/BatchHistory";
import { BatchView } from "./components/BatchView";
import { KeyGate, readStoredKey, storeKey } from "./components/KeyGate";
import { Uploader } from "./components/Uploader";
import { useHashRoute } from "./hooks/useHashRoute";

export function App() {
  const [apiKey, setApiKey] = useState<string | null>(readStoredKey);
  const [parsers, setParsers] = useState<ParsersResponse | null>(null);
  const [keyNotice, setKeyNotice] = useState<string | null>(null);
  const [batchId, navigate] = useHashRoute();
  const [historyVersion, setHistoryVersion] = useState(0);

  const api = useMemo(() => (apiKey ? new ApiClient(apiKey) : null), [apiKey]);
  const refreshHistory = useCallback(() => {
    setHistoryVersion((v) => v + 1);
  }, []);

  const forgetKey = useCallback((notice: string | null) => {
    storeKey(null);
    setApiKey(null);
    setParsers(null);
    setKeyNotice(notice);
  }, []);

  // A stored key from earlier in this tab: load the parsers (and find out if it still works).
  useEffect(() => {
    if (!api || parsers) return;
    api
      .parsers()
      .then(setParsers)
      .catch((caught: unknown) => {
        if (caught instanceof ApiError && caught.status === 401) {
          forgetKey("Your key no longer works. Enter a valid key.");
        } else {
          setKeyNotice(caught instanceof ApiError ? caught.message : "The server could not be reached.");
        }
      });
  }, [api, parsers, forgetKey]);

  if (!apiKey || !api) {
    return (
      <KeyGate
        notice={keyNotice}
        onAccepted={(key, loaded) => {
          setKeyNotice(null);
          setParsers(loaded);
          setApiKey(key);
        }}
      />
    );
  }

  return (
    <div className="layout">
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <p className="brand">PDF processor</p>
        <button
          type="button"
          className="quiet"
          onClick={() => {
            forgetKey(null);
          }}
        >
          Forget key
        </button>
      </header>
      <BatchHistory api={api} current={batchId} version={historyVersion} onOpen={navigate} />
      <main id="main" className="work" tabIndex={-1}>
        {!parsers ? (
          <p className="muted">{keyNotice ?? "Loading…"}</p>
        ) : batchId ? (
          <BatchView
            key={batchId}
            api={api}
            apiKey={apiKey}
            batchId={batchId}
            onDeleted={() => {
              refreshHistory();
              navigate(null);
            }}
            onStatusChange={refreshHistory}
          />
        ) : (
          <Uploader
            api={api}
            parsers={parsers}
            onUploaded={(id) => {
              refreshHistory();
              navigate(id);
            }}
          />
        )}
      </main>
    </div>
  );
}
