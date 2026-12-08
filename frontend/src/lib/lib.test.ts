import { batchIdFromHash } from "../hooks/useHashRoute";
import { pageRanges, warningText } from "./format";
import { checkSelection, formatBytes } from "./validate";

const limits = { max_file_bytes: 1000, max_files: 2, max_request_bytes: 1500, max_pages: 300 };
const pdf = (name: string, size: number, type = "application/pdf"): File => {
  const file = new File(["x"], name, { type });
  Object.defineProperty(file, "size", { value: size });
  return file;
};

describe("checkSelection mirrors the server's limits", () => {
  it("accepts PDFs within the limits", () => {
    expect(checkSelection([pdf("a.pdf", 500), pdf("b.PDF", 900)], limits).ok).toBe(true);
  });

  it("flags each bad file with a reason", () => {
    const check = checkSelection(
      [pdf("big.pdf", 1001), pdf("notes.txt", 10, "text/plain"), pdf("empty.pdf", 0)],
      { ...limits, max_files: 5, max_request_bytes: 10_000 },
    );
    expect(check.ok).toBe(false);
    expect(check.files.map((f) => f.problem)).toEqual([
      expect.stringContaining("Too large"),
      expect.stringContaining("Not a PDF"),
      "This file is empty.",
    ]);
  });

  it("limits the number of files and the total size", () => {
    expect(checkSelection([pdf("a.pdf", 1), pdf("b.pdf", 1), pdf("c.pdf", 1)], limits).problem).toContain(
      "at most 2 files",
    );
    expect(checkSelection([pdf("a.pdf", 900), pdf("b.pdf", 900)], limits).problem).toContain("at most");
    expect(checkSelection([], limits).ok).toBe(false);
  });
});

describe("formatting", () => {
  it("formats sizes", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(20 * 1024 * 1024)).toBe("20 MB");
    expect(formatBytes(1536)).toBe("1.5 KB");
  });

  it("compresses page lists into ranges", () => {
    expect(pageRanges([9, 2, 5, 6, 7, 2])).toBe("2, 5–7, 9");
    expect(pageRanges([4])).toBe("4");
  });

  it("explains warnings", () => {
    expect(warningText("pages_without_text:[2,3,4,9]")).toBe("Pages 2–4, 9: no text found.");
    expect(warningText("page_blocked:[3]")).toBe("Page 3: Gemini refused the content, left empty.");
    expect(warningText("something_new")).toBe("something_new");
  });

  it("routes only well-formed batch ids", () => {
    const id = "01a253bf-7288-7d32-b132-3faa60deffcc";
    expect(batchIdFromHash(`#/batches/${id}`)).toBe(id);
    expect(batchIdFromHash("#/batches/../../etc")).toBeNull();
    expect(batchIdFromHash("")).toBeNull();
  });
});
