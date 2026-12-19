"""Tests for STEP 7 Classic .SDF / .SEQ parser, validator, and normalizer."""

from pathlib import Path

from step7_mcp.models import SymbolEntry
from step7_mcp.sdf_parser import (
    infer_data_type,
    normalize_address,
    parse_sdf_text,
    parse_seq_text,
    read_symbol_file,
    sanitize_symbol_name,
    validate_symbol_entry,
    write_sdf_file,
)


def test_normalize_iec_and_german_addresses():
    assert normalize_address("I0.0") == "I 0.0"
    assert normalize_address("I   4.7") == "I 4.7"
    assert normalize_address("E 0.1") == "I 0.1"
    assert normalize_address("a4.2") == "Q 4.2"
    assert normalize_address("PEW256") == "PIW 256"
    assert normalize_address("PAW 272") == "PQW 272"
    assert normalize_address("Z 12") == "C 12"
    assert normalize_address("FC   10") == "FC 10"
    assert normalize_address("DB10.DBX0.3") == "DB10.DBX 0.3"


def test_infer_data_type():
    assert infer_data_type("I 0.0") == "BOOL"
    assert infer_data_type("Q 4.1") == "BOOL"
    assert infer_data_type("PIW 256") == "WORD"
    assert infer_data_type("MD 100") == "DWORD"
    assert infer_data_type("T 5") == "TIMER"
    assert infer_data_type("FC 1") == "FC 1"
    assert infer_data_type("DB 20") == "DB 20"


def test_sanitize_and_validate_limits():
    sanitized = sanitize_symbol_name("123 Main Conveyor-Motor Run Command Very Long Name!!")
    assert len(sanitized) <= 24
    assert sanitized.startswith("T_")
    assert " " not in sanitized

    too_long = SymbolEntry(symbol="A" * 25, address="I 0.0", data_type="BOOL", comment="ok")
    issues = validate_symbol_entry(too_long)
    assert any("24-character" in msg for msg in issues)

    valid = SymbolEntry(symbol="I_S101_ESTOP", address="I 0.0", data_type="BOOL", comment="[P.14] Emergency Stop")
    assert validate_symbol_entry(valid) == []


def test_sdf_roundtrip(tmp_path: Path):
    entries = [
        SymbolEntry(symbol="I_S101_ESTOP", address="I 0.0", data_type="BOOL", comment="[P.14] Emergency Stop"),
        SymbolEntry(symbol="Q_KM1_CONV", address="Q 4.0", data_type="BOOL", comment="[P.22] Main Conveyor"),
        SymbolEntry(symbol="FC_MOTOR", address="FC 1", data_type="FC 1", comment="Motor Control"),
    ]
    sdf_path = tmp_path / "symbols.sdf"
    write_sdf_file(sdf_path, entries, encoding="auto")

    loaded = read_symbol_file(sdf_path)
    assert len(loaded) == 3
    assert loaded[0].symbol == "I_S101_ESTOP"
    assert loaded[0].address == "I 0.0"
    assert loaded[2].address == "FC 1"
    assert loaded[2].data_type == "FC 1"


def test_parse_seq_tab_and_fixed():
    seq_text = (
        "I_START_PB\tE 0.0\tBOOL\tStart Pushbutton\n"
        "Q_MOTOR_RUN             A   4.0     BOOL      Motor Contactor\n"
    )
    parsed = parse_seq_text(seq_text)
    assert len(parsed) == 2
    assert parsed[0].address == "I 0.0"
    assert parsed[1].address == "Q 4.0"
    assert parsed[1].symbol == "Q_MOTOR_RUN"


def test_parse_sdf_german_export():
    sdf = '"E_NOTAUS","E     0.0","BOOL","Not-Aus Taster"\r\n"A_MOTOR","A     2.1","BOOL","Hauptmotor"\r\n'
    parsed = parse_sdf_text(sdf)
    assert parsed[0].address == "I 0.0"
    assert parsed[1].address == "Q 2.1"
