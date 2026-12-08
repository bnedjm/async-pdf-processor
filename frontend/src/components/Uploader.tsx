import { useId, useRef, useState, type DragEvent } from "react";

import { ApiError, type ApiClient } from "../api/client";
import type { ParserId, ParsersResponse } from "../api/types";
import { checkSelection, formatBytes } from "../lib/validate";

interface Props {
  api: ApiClient;
  parsers: ParsersResponse;
  onUploaded: (batchId: string) => void;
}

export function Uploader({ api, parsers, onUploaded }: Props) {
  const [files, setFiles] = useState<File[]>([]);
  const firstAvailable = parsers.parsers.find((p) => p.available)?.id ?? "pypdf";
  const [parser, setParser] = useState<ParserId>(firstAvailable);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const headingId = useId();
  const noticeId = useId();

  const check = checkSelection(files, parsers.limits);
  const sendsToGoogle = parsers.llm.available;

  function addFiles(list: FileList | null): void {
    if (!list) return;
    const incoming = Array.from(list);
    setFiles((current) => {
      const seen = new Set(current.map((f) => `${f.name}:${String(f.size)}`));
      return [...current, ...incoming.filter((f) => !seen.has(`${f.name}:${String(f.size)}`))];
    });
    setError(null);
  }

  function onDrop(event: DragEvent<HTMLDivElement>): void {
    event.preventDefault();
    setDragging(false);
    addFiles(event.dataTransfer.files);
  }

  async function upload(): Promise<void> {
    if (!check.ok) return;
    setUploading(true);
    setError(null);
    try {
      const result = await api.upload(files, parser);
      setFiles([]);
      onUploaded(result.batch_id);
    } catch (caught) {
      if (caught instanceof ApiError) {
        const wait = caught.retryAfterSeconds
          ? ` Try again in ${String(caught.retryAfterSeconds)} seconds.`
          : "";
        setError(`${caught.message}${wait}`);
      } else {
        setError("The upload failed. Try again.");
      }
    } finally {
      setUploading(false);
    }
  }

  return (
    <section className="uploader" aria-labelledby={headingId}>
      <h2 id={headingId}>Process PDFs</h2>

      <div
        className={`dropzone${dragging ? " dropzone-active" : ""}`}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => {
          setDragging(false);
        }}
        onDrop={onDrop}
      >
        <p>
          Drop PDFs here, or{" "}
          <button
            type="button"
            className="link-button"
            onClick={() => inputRef.current?.click()}
          >
            choose files
          </button>
          .
        </p>
        <p className="hint">
          Up to {parsers.limits.max_files} files, {formatBytes(parsers.limits.max_file_bytes)} each,{" "}
          {parsers.limits.max_pages} pages at most.
        </p>
        <input
          ref={inputRef}
          type="file"
          accept="application/pdf,.pdf"
          multiple
          hidden
          data-testid="file-input"
          onChange={(e) => {
            addFiles(e.target.files);
            e.target.value = "";
          }}
        />
      </div>

      {files.length > 0 && (
        <ul className="selection" aria-label="Selected files">
          {check.files.map(({ file, problem }) => (
            <li key={`${file.name}:${String(file.size)}`} className={problem ? "has-problem" : undefined}>
              <span className="selection-name">{file.name}</span>
              <span className="selection-size">{formatBytes(file.size)}</span>
              <button
                type="button"
                className="link-button"
                aria-label={`Remove ${file.name}`}
                onClick={() => {
                  setFiles((current) => current.filter((f) => f !== file));
                }}
              >
                Remove
              </button>
              {problem && <p className="error">{problem}</p>}
            </li>
          ))}
        </ul>
      )}
      {check.problem && (
        <p className="error" role="alert">
          {check.problem}
        </p>
      )}

      <fieldset className="parsers">
        <legend>Output</legend>
        {parsers.parsers.map((p) => (
          <label key={p.id} className={p.available ? undefined : "unavailable"}>
            <input
              type="radio"
              name="parser"
              value={p.id}
              checked={parser === p.id}
              disabled={!p.available}
              onChange={() => {
                setParser(p.id);
              }}
            />
            <span className="parser-choice">
              {p.output === "markdown" ? "Markdown" : "Plain text"}
              <span className="hint">
                {!p.available
                  ? `Unavailable: ${p.reason ?? "not configured"}`
                  : p.id === "gemini"
                    ? `Headings, tables and formulas, converted by ${parsers.llm.model}`
                    : "The text as stored in the PDF, extracted with PyPDF"}
              </span>
            </span>
          </label>
        ))}
      </fieldset>

      {sendsToGoogle && (
        <p id={noticeId} className="data-notice">
          {parsers.llm.data_notice}
        </p>
      )}

      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}

      <button
        type="button"
        className="primary"
        disabled={!check.ok || uploading}
        aria-describedby={sendsToGoogle ? noticeId : undefined}
        onClick={() => void upload()}
      >
        {uploading
          ? "Uploading…"
          : files.length > 1
            ? `Upload ${String(files.length)} files`
            : "Upload"}
      </button>
    </section>
  );
}
