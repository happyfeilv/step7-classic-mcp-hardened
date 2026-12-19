"""Tests for PDF Wiring Diagram analyzer using a synthetic Siemens S7-300 schematic PDF."""

from pathlib import Path

import pymupdf

from step7_mcp.pdf_wiring import (
    extract_io_candidates_heuristic,
    extract_page_text_layout,
    inspect_wiring_pdf,
    render_pdf_pages_to_images,
)


def _create_sample_wiring_pdf(pdf_path: Path) -> Path:
    doc = pymupdf.open()

    # Page 1: Cover page (no PLC I/O)
    p1 = doc.new_page()
    p1.insert_text((72, 100), "ELECTRICAL SCHEMATIC - CONVEYOR LINE 1", fontsize=14)
    p1.insert_text((72, 130), "Drawing No: EPLAN-2026-001", fontsize=11)

    # Page 2: Siemens S7-300 SM321 Digital Input Card (mixed IEC + German)
    p2 = doc.new_page()
    p2.insert_text((50, 50), "PLC RACK 0 SLOT 4 - S7-300 SM321 DI16x24VDC (6ES7 321-1BH02-0AA0)", fontsize=12)
    rows_di = [
        "CH0   I 0.0   -S101   Emergency Stop Pushbutton",
        "CH1   I 0.1   -S102   System Start Pushbutton",
        "CH2   E 0.2   -B201   Infeed Optical Sensor",
    ]
    y = 95
    for r in rows_di:
        p2.insert_text((50, y), r, fontsize=10)
        y += 22

    # Page 3: Siemens S7-300 SM322 Digital Output + SM331 Analog Input
    p3 = doc.new_page()
    p3.insert_text((50, 50), "PLC RACK 0 SLOT 5 - SM322 DO16x24VDC & SM331 AI8", fontsize=12)
    rows_do = [
        "CH0   Q 4.0   -KM1    Main Conveyor Motor Contactor",
        "CH1   A 4.1   -YV101  Diverter Solenoid Valve",
        "CH2   PIW 256 -PT301  Air Pressure Transmitter",
    ]
    y = 95
    for r in rows_do:
        p3.insert_text((50, y), r, fontsize=10)
        y += 22

    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


def test_pdf_wiring_end_to_end(tmp_path: Path):
    pdf_path = _create_sample_wiring_pdf(tmp_path / "wiring_diagram.pdf")

    # 1. Inspect PDF pages
    info = inspect_wiring_pdf(pdf_path, min_score=5)
    assert info["total_pages"] == 3
    io_page_nums = {p["page_number"] for p in info["candidate_io_pages"]}
    assert io_page_nums == {2, 3}

    # 2. Extract layout
    layouts = extract_page_text_layout(pdf_path, [2])
    assert len(layouts) == 1
    assert any("SM321" in row["text"] for row in layouts[0]["lines"])

    # 3. Extract heuristic I/O candidates
    candidates = extract_io_candidates_heuristic(pdf_path)
    by_addr = {c.address: c for c in candidates}
    assert set(by_addr.keys()) == {"I 0.0", "I 0.1", "I 0.2", "Q 4.0", "Q 4.1", "PIW 256"}
    assert by_addr["I 0.0"].device_tag == "-S101"
    assert by_addr["I 0.0"].page_number == 2
    assert by_addr["I 0.2"].device_tag == "-B201"
    assert by_addr["Q 4.0"].device_tag == "-KM1"
    assert by_addr["PIW 256"].data_type == "WORD"
    assert len(by_addr["Q 4.0"].symbol) <= 24

    # 4. Render target page to PNG
    img_dir = tmp_path / "imgs"
    rendered = render_pdf_pages_to_images(pdf_path, pages=[2], dpi=150, output_dir=img_dir)
    assert len(rendered) == 1
    assert Path(rendered[0]["image_path"]).exists()
    assert rendered[0]["width"] > 500
