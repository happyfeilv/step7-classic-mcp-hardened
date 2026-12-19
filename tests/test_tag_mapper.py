"""Tests for tag_mapper cross-checking, collision resolution, and safety guards."""

from pathlib import Path

from step7_mcp.awl_analyzer import build_used_address_inventory, parse_awl_source
from step7_mcp.models import PdfIoCandidate, SymbolEntry
from step7_mcp.server import step7_apply_tag_renames
from step7_mcp.tag_mapper import build_rename_plan, format_diff_markdown


def test_rename_plan_cross_check_and_collision():
    awl = """
FUNCTION FC 1 : VOID
BEGIN
NETWORK
      A I 0.0
      A I 0.1
      A I 0.2
      = Q 4.0
END_FUNCTION
"""
    blocks = parse_awl_source(awl)
    existing = [
        SymbolEntry(symbol="FC_MAIN", address="FC 1", data_type="FC 1", comment="Main FC"),
        SymbolEntry(symbol="OLD_START", address="I 0.0", data_type="BOOL", comment="Old name"),
    ]
    used = build_used_address_inventory(blocks, existing_symbols=existing)

    candidates = [
        # German E0.0 -> I 0.0 (rename existing)
        PdfIoCandidate(address="E0.0", symbol="I_S101_ESTOP", comment="Emergency Stop", device_tag="-S101", page_number=14),
        # Deliberate symbol collision with I 0.0
        PdfIoCandidate(address="I 0.1", symbol="I_S101_ESTOP", comment="Reset Pushbutton", device_tag="-S102", page_number=14),
        # Valid output
        PdfIoCandidate(address="A 4.0", symbol="Q_KM1_MOTOR_RUN", comment="Main Motor", device_tag="-KM1", page_number=22),
        # Spare channel not used in PLC
        PdfIoCandidate(address="I 0.7", symbol="I_SPARE_07", comment="Spare Channel", page_number=14),
    ]

    report, merged = build_rename_plan(
        candidates=candidates,
        existing_symbols=existing,
        used_addresses=used,
    )

    assert report.rename_count == 1
    assert report.create_count == 3
    assert report.conflict_count == 0
    assert report.matched_used_plc_addresses == 3
    assert "I 0.2" in report.unmapped_used_plc_addresses
    assert "I 0.7" in report.spare_pdf_addresses_not_in_plc

    by_addr = {e.address: e for e in merged}
    # Preserved untouched FC 1 symbol
    assert by_addr["FC 1"].symbol == "FC_MAIN"
    # Collision auto-resolved to _1
    assert by_addr["I 0.0"].symbol == "I_S101_ESTOP"
    assert by_addr["I 0.1"].symbol == "I_S101_ESTOP_1"
    assert by_addr["I 0.0"].comment == "[P.14] -S101 Emergency Stop"
    assert by_addr["Q 4.0"].symbol == "Q_KM1_MOTOR_RUN"

    md = format_diff_markdown(report)
    assert "I_S101_ESTOP" in md
    assert "`I 0.2`" in md


def test_apply_safety_guard_requires_confirm_and_offline_sdf(tmp_path: Path):
    out_sdf = tmp_path / "renamed.sdf"
    candidates = [
        {"address": "I 0.0", "symbol": "I_S101_ESTOP", "comment": "Emergency Stop", "page_number": 5},
    ]

    # Without confirm_apply=True, must NOT write file
    blocked = step7_apply_tag_renames(candidates=candidates, output_sdf_path=str(out_sdf), confirm_apply=False)
    assert blocked["applied"] is False
    assert not out_sdf.exists()

    # With confirm_apply=True and the precheck token, writes valid .SDF
    applied = step7_apply_tag_renames(
        candidates=candidates, output_sdf_path=str(out_sdf),
        confirm_apply=True, confirm_token=blocked["confirm_token"],
    )
    assert applied["applied"] is True
    assert out_sdf.exists()
    content = out_sdf.read_text(encoding="cp1252")
    assert "I_S101_ESTOP" in content
    assert "[P.5] Emergency Stop" in content
