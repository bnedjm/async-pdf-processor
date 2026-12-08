import type { DocumentStatus } from "../api/types";
import { STATUS_LABEL } from "../lib/format";

/** Text first, colour second: the label carries the meaning, not the colour. */
export function StatusBadge({ status }: { status: DocumentStatus }) {
  return (
    <span className={`status status-${status}`}>
      <span className="status-dot" aria-hidden="true" />
      {STATUS_LABEL[status]}
    </span>
  );
}
