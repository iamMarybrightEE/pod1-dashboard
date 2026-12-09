"""OCR for scanned LTB orders (PDFs with no text layer).

About 500 of the 17,143 orders (494 in the 2026 run) are page images. When OCR is available they are rendered
(pypdfium2, 300 dpi) and read with Tesseract; the text then goes through the same
PII masking (etl/redact.py) and rules as every other order. Nothing is stored but
the extracted fields, with ocr=True so results can be split by text source.

Needs, all optional (the pipeline runs without them and marks scans "no_text_layer"):
    pip install pypdfium2 pytesseract pillow
    winget install UB-Mannheim.TesseractOCR      (Windows; or apt install tesseract-ocr)
The Tesseract binary is found on PATH, in KIQ_TESSERACT, or in the default Windows folder.
"""
from __future__ import annotations

import io
import os
import shutil
from functools import lru_cache
from pathlib import Path

DPI = 300
_WINDOWS_DEFAULT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


@lru_cache(maxsize=1)
def tesseract_cmd() -> str | None:
    for c in (os.environ.get("KIQ_TESSERACT"), shutil.which("tesseract"), str(_WINDOWS_DEFAULT)):
        if c and Path(c).exists():
            return c
    return None


@lru_cache(maxsize=1)
def available() -> bool:
    try:
        import pypdfium2  # noqa: F401
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return tesseract_cmd() is not None


def ocr_pdf(data: bytes, dpi: int = DPI) -> tuple[str, int]:
    """Text of every page of a scanned PDF, and the page count."""
    import pypdfium2 as pdfium
    import pytesseract

    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd()
    pdf = pdfium.PdfDocument(io.BytesIO(data))
    try:
        pages = []
        for page in pdf:
            img = page.render(scale=dpi / 72).to_pil()
            pages.append(pytesseract.image_to_string(img, lang="eng", config="--psm 4"))
            page.close()
        return "\n".join(pages), len(pages)
    finally:
        pdf.close()
