import type { ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

// Model output is untrusted (docs/08, OWASP LLM02):
// - raw HTML is dropped (`skipHtml`, and no rehype-raw);
// - links keep only http, https and mailto URLs and open in a new tab without referrer;
// - images are shown as links and never fetched, so content can't call home.

const SAFE_PROTOCOLS = new Set(["http:", "https:", "mailto:"]);

export function safeUrl(url: string): string {
  const trimmed = url.trim();
  try {
    const parsed = new URL(trimmed, "https://relative.invalid/");
    if (parsed.origin === "https://relative.invalid") return ""; // relative: meaningless here
    return SAFE_PROTOCOLS.has(parsed.protocol) ? parsed.href : "";
  } catch {
    return "";
  }
}

function SafeLink({ href, children }: { href: string; children: ReactNode }) {
  if (!href) return <span className="md-dead-link">{children}</span>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow">
      {children}
    </a>
  );
}

const components: Components = {
  a: ({ href, children }) => <SafeLink href={safeUrl(href ?? "")}>{children}</SafeLink>,
  img: ({ src, alt }) => {
    const href = typeof src === "string" ? safeUrl(src) : "";
    const label = alt ? `Image: ${alt}` : "Image";
    return <SafeLink href={href}>{label}</SafeLink>;
  },
};

export function SafeMarkdown({ children }: { children: string }) {
  return (
    <div className="markdown">
      <Markdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        urlTransform={(url) => url}
        components={components}
      >
        {children}
      </Markdown>
    </div>
  );
}

/** PyPDF output: plain text, whitespace kept, nothing interpreted. */
export function PlainText({ children }: { children: string }) {
  return <pre className="page-text">{children}</pre>;
}
