import type { UploadLimits } from "../api/types";

export interface FileCheck {
  file: File;
  problem: string | null;
}

export interface SelectionCheck {
  files: FileCheck[];
  /** A problem with the selection as a whole (count, total size). */
  problem: string | null;
  ok: boolean;
}

const PDF_TYPES = new Set(["application/pdf", "application/x-pdf", ""]);

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${String(bytes)} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value >= 10 ? value.toFixed(0) : value.toFixed(1)} ${units[unit] ?? "GB"}`;
}

/** The same rules the server enforces (docs/03 "Upload limits"), checked before sending,
 * so a mistake is caught without uploading. The server stays the authority. */
export function checkSelection(files: File[], limits: UploadLimits): SelectionCheck {
  const checked = files.map((file): FileCheck => {
    if (!file.name.toLowerCase().endsWith(".pdf") || !PDF_TYPES.has(file.type)) {
      return { file, problem: "Not a PDF. Only .pdf files can be processed." };
    }
    if (file.size === 0) return { file, problem: "This file is empty." };
    if (file.size > limits.max_file_bytes) {
      return {
        file,
        problem: `Too large: ${formatBytes(file.size)}. The limit is ${formatBytes(limits.max_file_bytes)} per file.`,
      };
    }
    return { file, problem: null };
  });
  const total = files.reduce((sum, f) => sum + f.size, 0);
  let problem: string | null = null;
  if (files.length > limits.max_files) {
    problem = `Choose at most ${String(limits.max_files)} files per upload (you chose ${String(files.length)}).`;
  } else if (total > limits.max_request_bytes) {
    problem = `Together these files are ${formatBytes(total)}. One upload can be at most ${formatBytes(limits.max_request_bytes)}.`;
  }
  return {
    files: checked,
    problem,
    ok: files.length > 0 && problem === null && checked.every((c) => c.problem === null),
  };
}
