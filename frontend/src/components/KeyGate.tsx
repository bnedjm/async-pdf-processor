import { useId, useState, type SyntheticEvent } from "react";

import { ApiClient, ApiError } from "../api/client";
import type { ParsersResponse } from "../api/types";

export const KEY_STORAGE = "apiKey";

export function readStoredKey(): string | null {
  try {
    return window.sessionStorage.getItem(KEY_STORAGE);
  } catch {
    return null; // storage disabled: ask every time
  }
}

export function storeKey(key: string | null): void {
  try {
    if (key) window.sessionStorage.setItem(KEY_STORAGE, key);
    else window.sessionStorage.removeItem(KEY_STORAGE);
  } catch {
    // storage disabled: the key lives in memory for this page only
  }
}

interface Props {
  onAccepted: (key: string, parsers: ParsersResponse) => void;
  /** Shown when the previous key stopped working. */
  notice?: string | null;
}

/** Ask for an API key and check it against the API before keeping it. The key is
 * kept in session storage: it is forgotten when the tab is closed. */
export function KeyGate({ onAccepted, notice = null }: Props) {
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const inputId = useId();
  const helpId = useId();
  const errorId = useId();

  async function submit(event: SyntheticEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const candidate = key.trim();
    if (!candidate) {
      setError("Enter your API key.");
      return;
    }
    setChecking(true);
    setError(null);
    try {
      const parsers = await new ApiClient(candidate).parsers();
      storeKey(candidate);
      onAccepted(candidate, parsers);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        setError("This key isn't valid. Check for missing characters, or ask for a new key.");
      } else if (caught instanceof ApiError) {
        setError(caught.message);
      } else {
        setError("The key could not be checked. Try again.");
      }
    } finally {
      setChecking(false);
    }
  }

  return (
    <main className="gate">
      <h1 className="gate-title">PDF processor</h1>
      <p className="gate-lede">
        Turn PDFs into text or Markdown, page by page, with a summary of each file.
      </p>
      {notice && (
        <p className="gate-notice" role="status">
          {notice}
        </p>
      )}
      <form className="gate-form" onSubmit={(e) => void submit(e)} noValidate>
        <label htmlFor={inputId}>API key</label>
        <input
          id={inputId}
          type="password"
          autoComplete="off"
          spellCheck={false}
          value={key}
          onChange={(e) => {
            setKey(e.target.value);
          }}
          aria-describedby={error ? `${helpId} ${errorId}` : helpId}
          aria-invalid={error ? true : undefined}
        />
        <p id={helpId} className="hint">
          Keys start with <code>app_</code>. Create one with{" "}
          <code>python3 scripts/create_api_key.py --id your-name</code>. The key stays in this
          tab and is forgotten when you close it.
        </p>
        {error && (
          <p id={errorId} className="error" role="alert">
            {error}
          </p>
        )}
        <button type="submit" className="primary" disabled={checking}>
          {checking ? "Checking key…" : "Continue"}
        </button>
      </form>
    </main>
  );
}
