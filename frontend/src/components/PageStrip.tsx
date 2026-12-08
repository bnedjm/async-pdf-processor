import { useRef, type KeyboardEvent } from "react";

interface Props {
  pageCount: number;
  current: number;
  onSelect: (page: number) => void;
  /** Pages with a warning (empty, blocked, truncated): marked so they can be found. */
  flagged?: ReadonlySet<number>;
}

/** One mark per page: shows the document's length at a glance and jumps to a page.
 * Keyboard: one tab stop; arrow keys, Home and End move between pages. */
export function PageStrip({ pageCount, current, onSelect, flagged }: Props) {
  const listRef = useRef<HTMLOListElement>(null);

  function focusPage(page: number): void {
    const clamped = Math.min(pageCount, Math.max(1, page));
    onSelect(clamped);
    listRef.current?.querySelector<HTMLButtonElement>(`[data-page="${String(clamped)}"]`)?.focus();
  }

  function onKeyDown(event: KeyboardEvent<HTMLOListElement>): void {
    const moves: Record<string, number> = {
      ArrowRight: current + 1,
      ArrowDown: current + 1,
      ArrowLeft: current - 1,
      ArrowUp: current - 1,
      Home: 1,
      End: pageCount,
      PageDown: current + 10,
      PageUp: current - 10,
    };
    const target = moves[event.key];
    if (target === undefined) return;
    event.preventDefault();
    focusPage(target);
  }

  const pages = Array.from({ length: pageCount }, (_, i) => i + 1);
  return (
    <nav className="page-strip" aria-label="Pages">
      <ol ref={listRef} onKeyDown={onKeyDown} data-dense={pageCount > 60 ? "" : undefined}>
        {pages.map((page) => (
          <li key={page}>
            <button
              type="button"
              data-page={page}
              tabIndex={page === current ? 0 : -1}
              aria-current={page === current ? "page" : undefined}
              aria-label={`Page ${String(page)}${flagged?.has(page) ? ", has a warning" : ""}`}
              className={flagged?.has(page) ? "flagged" : undefined}
              onClick={() => {
                onSelect(page);
              }}
            />
          </li>
        ))}
      </ol>
      <p className="page-strip-position" aria-hidden="true">
        Page {current} of {pageCount}
      </p>
    </nav>
  );
}
