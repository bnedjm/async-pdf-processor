import { render } from "@testing-library/react";

import { PlainText, SafeMarkdown, safeUrl } from "./SafeMarkdown";

/** Render and return the container, after asserting nothing executable got through. */
function renderSafe(markdown: string): HTMLElement {
  const { container } = render(<SafeMarkdown>{markdown}</SafeMarkdown>);
  expect(container.querySelector("script, iframe, object, embed, img, style, form, svg")).toBeNull();
  for (const element of container.querySelectorAll("*")) {
    for (const attribute of element.attributes) {
      expect(attribute.name.startsWith("on"), `${attribute.name} on <${element.tagName}>`).toBe(false);
    }
  }
  for (const link of container.querySelectorAll("a")) {
    const href = link.getAttribute("href") ?? "";
    expect(href).toMatch(/^(https?:|mailto:)/);
    expect(link.getAttribute("rel")).toBe("noopener noreferrer nofollow");
    expect(link.getAttribute("target")).toBe("_blank");
  }
  return container;
}

// Model output and PDF content are untrusted (docs/08, OWASP LLM02).
const XSS_FIXTURES: [string, string][] = [
  ["script tag", "Hello <script>alert(1)</script> world"],
  ["img onerror", '<img src=x onerror="alert(1)">'],
  ["svg onload", '<svg onload="alert(1)"></svg>'],
  ["iframe", '<iframe src="https://evil.example"></iframe>'],
  ["inline event in html block", '<div onmouseover="alert(1)">hover</div>'],
  ["javascript link", "[click](javascript:alert(1))"],
  ["javascript link, mixed case and spaces", "[click]( JaVaScRiPt:alert(1) )"],
  ["entity-encoded javascript", "[click](jav&#x61;script:alert(1))"],
  ["data link", "[click](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)"],
  ["vbscript link", "[click](vbscript:msgbox(1))"],
  ["reference-style javascript link", "[click][x]\n\n[x]: javascript:alert(1)"],
  ["autolink javascript", "<javascript:alert(1)>"],
  ["markdown image (tracking pixel)", "![pixel](https://tracker.example/p.gif)"],
  ["image with javascript src", "![x](javascript:alert(1))"],
  ["style tag", "<style>body{display:none}</style>"],
  ["form", '<form action="https://evil.example"><input name="key"></form>'],
];

describe("SafeMarkdown", () => {
  it.each(XSS_FIXTURES)("neutralises %s", (_name, markdown) => {
    renderSafe(markdown);
  });

  it("shows raw HTML neither as markup nor as an element", () => {
    const container = renderSafe("before <b onclick=x>bold</b> after");
    expect(container.querySelector("b")).toBeNull();
  });

  it("drops unsafe links but keeps their text", () => {
    const container = renderSafe("[click](javascript:alert(1))");
    expect(container.querySelector("a")).toBeNull();
    expect(container.textContent).toContain("click");
  });

  it("keeps safe links, opening them without referrer", () => {
    const container = renderSafe("[docs](https://example.org/a?b=1) and <mailto:a@example.org>");
    const links = [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(links).toEqual(["https://example.org/a?b=1", "mailto:a@example.org"]);
  });

  it("turns images into links instead of loading them", () => {
    const container = renderSafe("![chart](https://example.org/chart.png)");
    const link = container.querySelector("a");
    expect(link?.getAttribute("href")).toBe("https://example.org/chart.png");
    expect(link?.textContent).toBe("Image: chart");
  });

  it("renders GitHub-flavoured Markdown structure", () => {
    const container = renderSafe(
      "# Title\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n- [x] done\n\n~~old~~ and **bold**",
    );
    expect(container.querySelector("h1")?.textContent).toBe("Title");
    expect(container.querySelectorAll("td")).toHaveLength(2);
    expect(container.querySelector("del")?.textContent).toBe("old");
    expect(container.querySelector("strong")?.textContent).toBe("bold");
  });

  it("leaves LaTeX as readable text", () => {
    const container = renderSafe("The space $\\mathbb{R}^3$ is flat.");
    expect(container.textContent).toContain("$\\mathbb{R}^3$");
  });
});

describe("safeUrl", () => {
  it.each([
    ["https://example.org", "https://example.org/"],
    ["http://example.org/x", "http://example.org/x"],
    ["mailto:a@example.org", "mailto:a@example.org"],
    ["javascript:alert(1)", ""],
    ["  javascript:alert(1)", ""],
    ["data:text/html,x", ""],
    ["file:///etc/passwd", ""],
    ["/relative/path", ""],
    ["//evil.example/x", "https://evil.example/x"],
    ["not a url at all", ""],
  ])("%s → %s", (input, expected) => {
    expect(safeUrl(input)).toBe(expected);
  });
});

describe("PlainText", () => {
  it("shows markup as literal text", () => {
    const { container } = render(<PlainText>{"<script>alert(1)</script> **not bold**"}</PlainText>);
    expect(container.querySelector("script, strong")).toBeNull();
    expect(container.textContent).toBe("<script>alert(1)</script> **not bold**");
  });
});
