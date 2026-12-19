"""Parser & analyzer for Siemens STEP 7 Classic .AWL / .STL exported source files."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from .models import DbField, ParsedBlock, SymbolEntry, UsedAddressInfo
from .sdf_parser import (
    _decode_bytes,
    get_address_area,
    infer_data_type,
    normalize_address,
)

# Block header matchers
_BLOCK_START_RE = re.compile(
    r"^\s*(ORGANIZATION_BLOCK|FUNCTION_BLOCK|FUNCTION|DATA_BLOCK|TYPE)\s+(.+?)\s*$",
    re.IGNORECASE,
)

_BLOCK_END_MAP = {
    "ORGANIZATION_BLOCK": "END_ORGANIZATION_BLOCK",
    "FUNCTION_BLOCK": "END_FUNCTION_BLOCK",
    "FUNCTION": "END_FUNCTION",
    "DATA_BLOCK": "END_DATA_BLOCK",
    "TYPE": "END_TYPE",
}

_BLOCK_SHORT_TYPE = {
    "ORGANIZATION_BLOCK": "OB",
    "FUNCTION_BLOCK": "FB",
    "FUNCTION": "FC",
    "DATA_BLOCK": "DB",
    "TYPE": "UDT",
}

_ABS_BLOCK_ID_RE = re.compile(r"^(OB|FB|FC|DB|UDT)\s*(\d+)\b", re.IGNORECASE)
_INSTANCE_FB_RE = re.compile(r"^\s*(FB|SFB)\s*(\d+)\s*$", re.IGNORECASE)
_INSTANCE_SYM_FB_RE = re.compile(r'^\s*"([^"]+)"\s*$')

_VAR_SECTION_RE = re.compile(
    r"^\s*(VAR_INPUT|VAR_OUTPUT|VAR_IN_OUT|VAR_TEMP|VAR|STRUCT)\s*$",
    re.IGNORECASE,
)
_VAR_END_RE = re.compile(r"^\s*(END_VAR|END_STRUCT)\s*;?\s*$", re.IGNORECASE)

# Declaration line: name : TYPE := init ; // comment
_DECL_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([^;:=]+?)(?:\s*:=\s*([^;]+?))?\s*;\s*(?://\s*(.*))?$"
)

# Call statements
_CALL_RE = re.compile(
    r'\b(?:CALL|UC|CC)\s+((?:FB|FC|SFB|SFC)\s*\d+|"[^"]+")(?:\s*,\s*(DB\s*\d+|"[^"]+"))?',
    re.IGNORECASE,
)

# Address extraction regexes for instruction body (after stripping comments & strings)
_INSTR_DB_ELEM_RE = re.compile(
    r"(?<![A-Za-z0-9_#])(DB\s*\d+\s*\.\s*(?:DBX\s*\d+\.[0-7]|DB[BWD]\s*\d+))(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_INSTR_BIT_RE = re.compile(
    r"(?<![A-Za-z0-9_.#])([IQMEA]\s*\d+\.[0-7])(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_INSTR_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_.#])((?:PI|PQ|PE|PA)[BWD]\s*\d+|[IQMEA][BWD]\s*\d+)(?![A-Za-z0-9_.])",
    re.IGNORECASE,
)
_INSTR_TIMER_COUNTER_RE = re.compile(
    r"(?<![A-Za-z0-9_.#])([TCZ]\s+\d+)(?![A-Za-z0-9_.#])",
    re.IGNORECASE,
)
# Also match e.g. 'SD T1', 'A T5', 'CU C2', 'S Z10' (without space after T/C/Z, only after opcode/space)
_INSTR_TC_COMPACT_RE = re.compile(
    r"(?:^|[\s,])([TCZ]\d+)(?=$|[\s,;])",
    re.IGNORECASE,
)


def _strip_comment_and_strings(line: str) -> str:
    """Remove // comments and single-quoted string literals from an AWL line."""
    # Remove single-quoted literals first
    no_str = re.sub(r"'[^']*'", "''", line)
    idx = no_str.find("//")
    if idx != -1:
        no_str = no_str[:idx]
    return no_str


def parse_awl_source(text: str) -> list[ParsedBlock]:
    """Parse one or more STEP 7 Classic blocks from exported .AWL / .STL source text."""
    blocks: list[ParsedBlock] = []
    lines = text.splitlines()
    i = 0
    total = len(lines)

    while i < total:
        m = _BLOCK_START_RE.match(lines[i])
        if not m:
            i += 1
            continue

        kind_full = m.group(1).upper()
        end_token = _BLOCK_END_MAP[kind_full]
        raw_id_part = m.group(2).strip()
        # FUNCTION FC 1 : VOID -> strip return type
        if ":" in raw_id_part and kind_full == "FUNCTION":
            raw_id_part = raw_id_part.split(":", 1)[0].strip()

        block_lines = [lines[i]]
        i += 1
        while i < total:
            block_lines.append(lines[i])
            if lines[i].strip().upper().startswith(end_token):
                i += 1
                break
            i += 1

        blocks.append(_parse_single_block(kind_full, raw_id_part, block_lines))

    return blocks


def _parse_single_block(kind_full: str, raw_id: str, lines: list[str]) -> ParsedBlock:
    short_type = _BLOCK_SHORT_TYPE[kind_full]
    block_num: int | None = None
    m_abs = _ABS_BLOCK_ID_RE.match(raw_id)
    if m_abs:
        block_num = int(m_abs.group(2))
        canonical_id = f"{short_type} {block_num}"
    else:
        canonical_id = raw_id

    parsed = ParsedBlock(
        block_type=short_type,
        block_number=block_num,
        raw_identifier=canonical_id,
        raw_source="\n".join(lines),
    )

    in_begin = False
    section: str | None = None
    called_seen: set[str] = set()
    used_seen: set[str] = set()

    for idx, line in enumerate(lines[1:-1], start=1):
        stripped = line.strip()
        upper = stripped.upper()

        if not in_begin:
            # Header metadata
            if upper.startswith("TITLE"):
                val = stripped.split("=", 1)[1].strip() if "=" in stripped else ""
                if not parsed.title:
                    parsed.title = val
                continue
            if upper.startswith("VERSION"):
                parsed.version = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
                continue
            if upper.startswith("AUTHOR"):
                parsed.author = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
                continue
            if upper.startswith("FAMILY"):
                parsed.family = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
                continue
            if upper.startswith("NAME"):
                parsed.name_header = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
                continue
            if stripped.startswith("//") and idx <= 6 and not parsed.comment:
                parsed.comment = stripped.lstrip("/").strip()
                continue

            # Instance DB detection (e.g. DATA_BLOCK DB 10 \n FB 10 \n BEGIN)
            if short_type == "DB" and section is None:
                m_inst = _INSTANCE_FB_RE.match(stripped)
                if m_inst:
                    parsed.is_instance_db = True
                    parsed.instance_of = f"{m_inst.group(1).upper()} {int(m_inst.group(2))}"
                    continue
                m_inst_sym = _INSTANCE_SYM_FB_RE.match(stripped)
                if m_inst_sym:
                    parsed.is_instance_db = True
                    parsed.instance_of = f'"{m_inst_sym.group(1)}"'
                    continue

            if upper == "BEGIN":
                in_begin = True
                section = None
                continue

            m_sec = _VAR_SECTION_RE.match(stripped)
            if m_sec:
                section = m_sec.group(1).upper()
                continue
            if _VAR_END_RE.match(stripped):
                section = None
                continue

            if section:
                m_decl = _DECL_LINE_RE.match(line)
                if m_decl:
                    field = DbField(
                        name=m_decl.group(1),
                        data_type=m_decl.group(2).strip(),
                        initial_value=(m_decl.group(3) or "").strip(),
                        comment=(m_decl.group(4) or "").strip(),
                        section=section,
                    )
                    if section == "VAR_INPUT":
                        parsed.inputs.append(field)
                    elif section == "VAR_OUTPUT":
                        parsed.outputs.append(field)
                    elif section == "VAR_IN_OUT":
                        parsed.in_outs.append(field)
                    elif section == "VAR":
                        parsed.statics.append(field)
                    elif section == "VAR_TEMP":
                        parsed.temps.append(field)
                    elif section == "STRUCT":
                        parsed.db_fields.append(field)
            continue

        # Inside BEGIN ... END_*
        if upper == "NETWORK":
            parsed.network_count += 1
            continue
        if upper.startswith("TITLE"):
            continue

        # Skip initial value assignments inside DATA_BLOCK BEGIN section
        if short_type == "DB":
            continue

        code_line = _strip_comment_and_strings(line).strip()
        if not code_line:
            continue

        # Calls
        for m_call in _CALL_RE.finditer(code_line):
            callee = m_call.group(1).strip()
            if not callee.startswith('"'):
                callee = normalize_address(callee)
            inst_db = m_call.group(2)
            if inst_db:
                inst_db_norm = inst_db.strip() if inst_db.strip().startswith('"') else normalize_address(inst_db)
                call_sig = f"{callee} ({inst_db_norm})"
            else:
                call_sig = callee
            if call_sig not in called_seen:
                called_seen.add(call_sig)
                parsed.called_blocks.append(call_sig)

        # Addresses (extract DB elements first, then mask them so 'DB10.DBX0.0' isn't double-matched)
        masked_line = code_line
        for m_db in _INSTR_DB_ELEM_RE.finditer(masked_line):
            addr = normalize_address(m_db.group(1))
            if addr not in used_seen:
                used_seen.add(addr)
                parsed.used_addresses.append(addr)
        masked_line = _INSTR_DB_ELEM_RE.sub(" ", masked_line)

        # Remove P# pointer prefixes and S5T# / T# time literals before scanning
        masked_line = re.sub(r"\b(?:S5T|T|D|TOD|DT|C|B|W|DW|P)#[^\s,;]+", " ", masked_line, flags=re.IGNORECASE)
        # Remove symbolic double-quoted identifiers
        masked_line = re.sub(r'"[^"]+"', " ", masked_line)

        for regex in (_INSTR_BIT_RE, _INSTR_WORD_RE, _INSTR_TIMER_COUNTER_RE, _INSTR_TC_COMPACT_RE):
            for m_addr in regex.finditer(masked_line):
                addr = normalize_address(m_addr.group(1))
                if addr and addr not in used_seen:
                    used_seen.add(addr)
                    parsed.used_addresses.append(addr)

    return parsed


def parse_awl_file(path: str | Path, encoding: str | None = None) -> list[ParsedBlock]:
    """Read and parse a .AWL / .STL source file."""
    text = _decode_bytes(Path(path).read_bytes(), encoding=encoding)
    return parse_awl_source(text)


def build_used_address_inventory(
    blocks: list[ParsedBlock],
    existing_symbols: list[SymbolEntry] | None = None,
    areas: set[str] | None = None,
) -> list[UsedAddressInfo]:
    """Aggregate all PLC addresses referenced across parsed blocks.

    Args:
        blocks: Parsed blocks from `parse_awl_source`.
        existing_symbols: Optional current symbol table entries to annotate known names.
        areas: Optional filter set of normalized area prefixes (e.g. {'I', 'Q', 'PIW', 'PQW', 'IW', 'QW'}).
    """
    sym_by_addr: dict[str, SymbolEntry] = {}
    if existing_symbols:
        for sym in existing_symbols:
            sym_by_addr[normalize_address(sym.address)] = sym

    block_refs: dict[str, list[str]] = defaultdict(list)
    counts: dict[str, int] = defaultdict(int)

    for blk in blocks:
        blk_id = blk.raw_identifier
        for addr in blk.used_addresses:
            norm = normalize_address(addr)
            area = get_address_area(norm)
            if areas and area not in areas:
                continue
            counts[norm] += 1
            if blk_id not in block_refs[norm]:
                block_refs[norm].append(blk_id)

    inventory: list[UsedAddressInfo] = []
    for addr in sorted(block_refs.keys(), key=_address_sort_key):
        existing = sym_by_addr.get(addr)
        inventory.append(
            UsedAddressInfo(
                address=addr,
                area=get_address_area(addr),
                inferred_data_type=existing.data_type if existing else infer_data_type(addr),
                used_in_blocks=block_refs[addr],
                occurrence_count=counts[addr],
                current_symbol=existing.symbol if existing else "",
                current_comment=existing.comment if existing else "",
            )
        )
    return inventory


def _address_sort_key(address: str) -> tuple[int, str, int, int]:
    area_order = {
        "I": 1,
        "IB": 2,
        "IW": 3,
        "ID": 4,
        "PIB": 5,
        "PIW": 6,
        "PID": 7,
        "Q": 10,
        "QB": 11,
        "QW": 12,
        "QD": 13,
        "PQB": 14,
        "PQW": 15,
        "PQD": 16,
        "M": 20,
        "MB": 21,
        "MW": 22,
        "MD": 23,
        "T": 30,
        "C": 31,
        "DB": 40,
    }
    area = get_address_area(address)
    nums = [int(x) for x in re.findall(r"\d+", address)]
    n1 = nums[0] if len(nums) > 0 else 0
    n2 = nums[1] if len(nums) > 1 else 0
    return (area_order.get(area, 99), area, n1, n2)
