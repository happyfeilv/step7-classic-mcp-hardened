"""PDF Wiring Diagram analyzer using PyMuPDF (fitz).

Supports both:
  1. Native CAD / EPLAN / AutoCAD Electrical vector PDFs (text + coordinate extraction + heuristic I/O parser)
  2. Scanned or complex schematic PDFs (auto-detect PLC I/O pages and render high-DPI PNGs for Vision LLM extraction)
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

import pymupdf

from .models import PdfIoCandidate, PdfPageSummary
from .sdf_parser import infer_data_type, normalize_address, sanitize_symbol_name

# Keywords strongly indicative of Siemens S7 PLC I/O wiring schematic pages
_PLC_KEYWORDS: list[tuple[str, int]] = [
    ("SM321", 8),
    ("SM322", 8),
    ("SM323", 8),
    ("SM331", 8),
    ("SM332", 8),
    ("SM 321", 8),
    ("SM 322", 8),
    ("SM 323", 8),
    ("SM 331", 8),
    ("SM 332", 8),
    ("6ES7", 7),
    ("S7-300", 6),
    ("S7-400", 6),
    ("ET200", 5),
    ("ET 200", 5),
    ("DIGITAL INPUT", 6),
    ("DIGITAL OUTPUT", 6),
    ("ANALOG INPUT", 6),
    ("ANALOG OUTPUT", 6),
    ("PLC INPUT", 6),
    ("PLC OUTPUT", 6),
    ("DI 32", 5),
    ("DI 16", 5),
    ("DO 32", 5),
    ("DO 16", 5),
    ("DI32", 5),
    ("DI16", 5),
    ("DO32", 5),
    ("DO16", 5),
    ("AI8", 5),
    ("AO4", 5),
    ("EINGANG", 4),
    ("AUSGANG", 4),
    ("PLC", 2),
    ("RACK", 2),
    ("SLOT", 2),
    ("24VDC", 1),
]

# Detect PLC I/O addresses in wiring diagram text (IEC and German notation)
_PDF_ADDR_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"((?:PIW|PQW|PEW|PAW|PID|PQD|IW|QW|EW|AW|IB|QB|EB|AB)\s*\d+|"
    r"(?:I|Q|E|A)\s*\d{1,4}\.[0-7])"
    r"(?![A-Za-z0-9_.])",
    re.IGNORECASE,
)

# Typical electrical device tags: -S101, -B12, -KM1, -YV203, +CAB1-PT101, K101, M1
_DEVICE_TAG_RE = re.compile(r"(?:^|\s)([+-]?[A-Z]{1,3}\d{1,4}[A-Z0-9.-]*)(?=\s|$)")


def inspect_wiring_pdf(
    pdf_path: str | Path,
    min_score: int = 1,
    max_pages: int | None = None,
) -> dict[str, Any]:
    """Scan a wiring diagram PDF and rank pages most likely to contain PLC I/O cards."""
    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"Wiring diagram PDF not found: {path}")

    doc = pymupdf.open(str(path))
    try:
        total_pages = len(doc)
        limit = min(total_pages, max_pages) if max_pages else total_pages
        summaries: list[PdfPageSummary] = []
        scanned_pages: list[int] = []

        for idx in range(limit):
            page = doc[idx]
            page_num = idx + 1
            text = page.get_text("text") or ""
            upper = text.upper()
            images = page.get_images(full=False)
            is_scanned = len(text.strip()) < 40 and len(images) > 0
            if is_scanned:
                scanned_pages.append(page_num)

            score = 0
            matched_kw: list[str] = []
            for kw, weight in _PLC_KEYWORDS:
                if kw in upper:
                    score += weight
                    matched_kw.append(kw)

            found_addrs: list[str] = []
            seen_addrs: set[str] = set()
            for m in _PDF_ADDR_RE.finditer(text):
                norm = normalize_address(m.group(1))
                if norm and norm not in seen_addrs:
                    seen_addrs.add(norm)
                    found_addrs.append(norm)

            score += min(len(found_addrs) * 3, 30)

            if score >= min_score or is_scanned:
                snippet = re.sub(r"\s+", " ", text).strip()[:240]
                summaries.append(
                    PdfPageSummary(
                        page_number=page_num,
                        score=score,
                        matched_keywords=matched_kw,
                        detected_addresses=found_addrs[:40],
                        text_snippet=snippet,
                        is_likely_scanned=is_scanned,
                    )
                )

        summaries.sort(key=lambda p: (-p.score, p.page_number))
        return {
            "pdf_path": str(path),
            "total_pages": total_pages,
            "candidate_io_pages": [s.model_dump() for s in summaries if not s.is_likely_scanned and s.score >= min_score],
            "scanned_pages": scanned_pages,
            "recommendation": (
                "Scanned pages detected: use render_wiring_pdf_pages to inspect them visually with a Vision model."
                if scanned_pages
                else "Vector text detected: you can use extract_wiring_pdf_io or render_wiring_pdf_pages for visual verification."
            ),
        }
    finally:
        doc.close()


def render_pdf_pages_to_images(
    pdf_path: str | Path,
    pages: list[int],
    dpi: int = 200,
    output_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Render specific 1-based PDF pages to high-DPI PNG images for visual schematic inspection."""
    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"Wiring diagram PDF not found: {path}")

    out_dir = Path(output_dir) if output_dir else (Path(tempfile.gettempdir()) / "step7_classic_mcp" / "pdf_pages")
    out_dir.mkdir(parents=True, exist_ok=True)

    doc = pymupdf.open(str(path))
    rendered: list[dict[str, Any]] = []
    try:
        total = len(doc)
        zoom = dpi / 72.0
        mat = pymupdf.Matrix(zoom, zoom)
        for p_num in pages:
            if p_num < 1 or p_num > total:
                continue
            page = doc[p_num - 1]
            pix = page.get_pixmap(matrix=mat, alpha=False)
            out_file = out_dir / f"{path.stem}_page_{p_num:03d}.png"
            pix.save(str(out_file))
            rendered.append(
                {
                    "page_number": p_num,
                    "image_path": str(out_file),
                    "width": pix.width,
                    "height": pix.height,
                    "dpi": dpi,
                }
            )
    finally:
        doc.close()
    return rendered


def extract_page_text_layout(
    pdf_path: str | Path,
    pages: list[int],
) -> list[dict[str, Any]]:
    """Extract spatially ordered lines (sorted top-to-bottom, left-to-right) from PDF pages."""
    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"Wiring diagram PDF not found: {path}")

    doc = pymupdf.open(str(path))
    result: list[dict[str, Any]] = []
    try:
        total = len(doc)
        for p_num in pages:
            if p_num < 1 or p_num > total:
                continue
            page = doc[p_num - 1]
            words = page.get_text("words")  # (x0, y0, x1, y1, word, block_no, line_no, word_no)
            # Group words into horizontal rows using y0 tolerance (~4 pt)
            rows: list[list[tuple]] = []
            for w in sorted(words, key=lambda item: (round(item[1] / 4.0), item[0])):
                if not rows or abs(w[1] - rows[-1][0][1]) > 4.5:
                    rows.append([w])
                else:
                    rows[-1].append(w)

            lines: list[dict[str, Any]] = []
            for row in rows:
                row_sorted = sorted(row, key=lambda item: item[0])
                line_text = " ".join(item[4] for item in row_sorted).strip()
                if line_text:
                    lines.append(
                        {
                            "y": round(row_sorted[0][1], 1),
                            "x": round(row_sorted[0][0], 1),
                            "text": line_text,
                        }
                    )
            result.append({"page_number": p_num, "lines": lines})
    finally:
        doc.close()
    return result


def extract_io_candidates_heuristic(
    pdf_path: str | Path,
    pages: list[int] | None = None,
    include_area_prefix: bool = True,
) -> list[PdfIoCandidate]:
    """Heuristically extract PLC I/O tag candidates from tabular vector CAD wiring diagrams.

    Works best on EPLAN / AutoCAD Electrical I/O overview sheets where each row contains:
        <Address>  [<DeviceTag>]  <Description>
    For complex visual schematics or scanned PDFs, use `render_pdf_pages_to_images` and pass
    vision-verified candidates into `preview_tag_rename`.
    """
    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"Wiring diagram PDF not found: {path}")

    if not pages:
        inspection = inspect_wiring_pdf(path, min_score=3)
        pages = [p["page_number"] for p in inspection["candidate_io_pages"]]

    if not pages:
        return []

    layouts = extract_page_text_layout(path, pages)
    candidates: list[PdfIoCandidate] = []
    seen_addrs: set[str] = set()

    for page_data in layouts:
        p_num = page_data["page_number"]
        for row in page_data["lines"]:
            line_text = row["text"]
            matches = list(_PDF_ADDR_RE.finditer(line_text))
            if not matches:
                continue

            # Only handle lines with a single clear address per row (typical I/O table row)
            if len(matches) == 1:
                m = matches[0]
                norm_addr = normalize_address(m.group(1))
                if not norm_addr or norm_addr in seen_addrs:
                    continue

                remainder = (line_text[: m.start()] + " " + line_text[m.end() :]).strip()
                remainder = re.sub(r"^[\|\-:,;\s]+|[\|\-:,;\s]+$", "", remainder)
                # Strip channel numbers like "CH0", "Ch.0", "0", "1" at start
                remainder = re.sub(r"^(?:CH\.?\s*\d+|PIN\s*\d+|\d{1,2})\s+", "", remainder, flags=re.IGNORECASE)

                if not remainder:
                    continue

                device_tag = ""
                desc = remainder
                m_dev = _DEVICE_TAG_RE.search(remainder)
                if m_dev:
                    cand_dev = m_dev.group(1).strip()
                    # Avoid treating generic words like "24V" or "DI16" as device tags
                    if not re.match(r"^(?:24V|0V|DC|AC|DI\d+|DO\d+|AI\d+|AO\d+|NC|NO)$", cand_dev, re.IGNORECASE):
                        device_tag = cand_dev
                        desc = (remainder[: m_dev.start()] + " " + remainder[m_dev.end() :]).strip()
                        desc = re.sub(r"\s+", " ", desc).strip(" -|:,;")

                symbol = _build_suggested_symbol(
                    norm_addr,
                    device_tag=device_tag,
                    description=desc or remainder,
                    include_area_prefix=include_area_prefix,
                )
                comment = f"{device_tag} {desc}".strip() if device_tag else (desc or remainder)

                seen_addrs.add(norm_addr)
                candidates.append(
                    PdfIoCandidate(
                        address=norm_addr,
                        symbol=symbol,
                        data_type=infer_data_type(norm_addr),
                        comment=comment,
                        device_tag=device_tag,
                        page_number=p_num,
                        confidence="medium",
                    )
                )

    return candidates


def _build_suggested_symbol(
    norm_addr: str,
    device_tag: str,
    description: str,
    include_area_prefix: bool = True,
) -> str:
    """Construct a clean <=24-char STEP 7 symbol name from address, device tag, and description."""
    area = norm_addr.split(" ", 1)[0]
    prefix = ""
    if include_area_prefix:
        if area.startswith("PI") or area.startswith("I"):
            prefix = "I_" if area == "I" else f"{area}_"
        elif area.startswith("PQ") or area.startswith("Q"):
            prefix = "Q_" if area == "Q" else f"{area}_"

    dev_clean = re.sub(r"^[+-]+", "", device_tag).strip()
    dev_clean = re.sub(r"[^A-Za-z0-9]", "", dev_clean)

    # Extract meaningful keywords from description (skip common filler words)
    stop_words = {"THE", "AND", "FOR", "WITH", "FROM", "INTO", "OF", "TO", "IN", "ON", "AT", "A", "AN", "BY"}
    words = [
        w.upper()
        for w in re.findall(r"[A-Za-z0-9]+", description)
        if w.upper() not in stop_words and len(w) > 1
    ]

    parts: list[str] = []
    if dev_clean:
        parts.append(dev_clean.upper())
    parts.extend(words[:3])

    raw_name = prefix + "_".join(parts) if parts else f"{prefix}TAG"
    return sanitize_symbol_name(raw_name)
