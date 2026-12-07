# Sample PDFs: attribution

The files in this directory are unmodified copies from the
[py-pdf/sample-files](https://github.com/py-pdf/sample-files) repository. That repository
licenses every PDF under **Creative Commons Attribution-ShareAlike 4.0 International
(CC BY-SA 4.0)**: <https://creativecommons.org/licenses/by-sa/4.0/>.
They're redistributed here unmodified, for demonstration and testing only, and keep that licence.

| File here | Original path in py-pdf/sample-files | Why it's included |
|---|---|---|
| `latex-4-pages.pdf` | `004-pdflatex-4-pages/pdflatex-4-pages.pdf` | Short multi-page text document |
| `geotopo-thesis-117-pages.pdf` | `009-pdflatex-geotopo/GeoTopo.pdf` | Long real-world document (German thesis, 117 pages) |
| `libreoffice-1-page.pdf` | `002-trivial-libre-office-writer/002-trivial-libre-office-writer.pdf` | Office-generated PDF |
| `images-only-6-pages.pdf` | `007-imagemagick-images/imagemagick-images.pdf` | No text layer: PyPDF reports `pages_without_text`; use Gemini |
| `password-protected.pdf` | `005-libreoffice-writer-password/libreoffice-writer-password.pdf` | Needs a password: fails with `encrypted_pdf` |

Integrity: `sha256sum -c SHA256SUMS`.

Per ADR-0010, these are public, non-sensitive documents, which makes them safe to use
with the Gemini free tier.
