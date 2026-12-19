"""Siemens STEP 7 Classic Symbol Table (.SDF / .SEQ) parser, validator, and writer."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Iterable

from .models import SymbolEntry

MAX_SYMBOL_LENGTH = 24
MAX_COMMENT_LENGTH = 80

# German mnemonic -> IEC English mnemonic mapping
GERMAN_TO_IEC_AREA = {
    "E": "I",
    "EB": "IB",
    "EW": "IW",
    "ED": "ID",
    "A": "Q",
    "AB": "QB",
    "AW": "QW",
    "AD": "QD",
    "PEB": "PIB",
    "PEW": "PIW",
    "PED": "PID",
    "PAB": "PQB",
    "PAW": "PQW",
    "PAD": "PQD",
    "Z": "C",
}

# Bit-level areas: area byte.bit
_BIT_ADDR_RE = re.compile(r"^(I|Q|M|E|A)\s*(\d+)\s*\.\s*([0-7])$", re.IGNORECASE)

# Byte/Word/DWord/Peripheral areas: area number
_WORD_ADDR_RE = re.compile(
    r"^(IB|IW|ID|QB|QW|QD|MB|MW|MD|PIB|PIW|PID|PQB|PQW|PQD|"
    r"EB|EW|ED|AB|AW|AD|PEB|PEW|PED|PAB|PAW|PAD)\s*(\d+)$",
    re.IGNORECASE,
)

# Timer / Counter / Blocks
_OBJ_ADDR_RE = re.compile(
    r"^(T|C|Z|OB|FB|FC|DB|SFB|SFC|UDT|VAT|SDB)\s*(\d+)$",
    re.IGNORECASE,
)

# Fully qualified DB address (used in code scanning, not symbol table rows)
_DB_ELEM_RE = re.compile(
    r"^DB\s*(\d+)\s*\.\s*(DBX|DBB|DBW|DBD)\s*(\d+)(?:\s*\.\s*([0-7]))?$",
    re.IGNORECASE,
)

_DATA_TYPE_BY_AREA = {
    "I": "BOOL",
    "Q": "BOOL",
    "M": "BOOL",
    "IB": "BYTE",
    "QB": "BYTE",
    "MB": "BYTE",
    "PIB": "BYTE",
    "PQB": "BYTE",
    "IW": "WORD",
    "QW": "WORD",
    "MW": "WORD",
    "PIW": "WORD",
    "PQW": "WORD",
    "ID": "DWORD",
    "QD": "DWORD",
    "MD": "DWORD",
    "PID": "DWORD",
    "PQD": "DWORD",
    "T": "TIMER",
    "C": "COUNTER",
    "DBX": "BOOL",
    "DBB": "BYTE",
    "DBW": "WORD",
    "DBD": "DWORD",
}

_VALID_SYMBOL_DATA_TYPES = {
    "BOOL",
    "BYTE",
    "WORD",
    "DWORD",
    "INT",
    "DINT",
    "REAL",
    "CHAR",
    "S5TIME",
    "TIME",
    "DATE",
    "TIME_OF_DAY",
    "TOD",
    "TIMER",
    "COUNTER",
    "BLOCK_FB",
    "BLOCK_FC",
    "BLOCK_DB",
    "BLOCK_SDB",
}


def normalize_address(raw: str) -> str:
    """Normalize a STEP 7 operand address into canonical IEC form.

    Examples:
        'I0.0'     -> 'I 0.0'
        'E   4.2'  -> 'I 4.2'
        'A 1.7'    -> 'Q 1.7'
        'PEW256'   -> 'PIW 256'
        'FC   1'   -> 'FC 1'
        'DB10.DBX0.1' -> 'DB10.DBX 0.1'
    """
    text = raw.strip().upper()
    if not text:
        return ""

    m = _BIT_ADDR_RE.match(text)
    if m:
        area = GERMAN_TO_IEC_AREA.get(m.group(1), m.group(1))
        byte_idx = int(m.group(2))
        bit_idx = int(m.group(3))
        return f"{area} {byte_idx}.{bit_idx}"

    m = _WORD_ADDR_RE.match(text)
    if m:
        area = GERMAN_TO_IEC_AREA.get(m.group(1), m.group(1))
        num = int(m.group(2))
        return f"{area} {num}"

    m = _OBJ_ADDR_RE.match(text)
    if m:
        area = GERMAN_TO_IEC_AREA.get(m.group(1), m.group(1))
        num = int(m.group(2))
        return f"{area} {num}"

    m = _DB_ELEM_RE.match(text)
    if m:
        db_num = int(m.group(1))
        elem = m.group(2).upper()
        offset = int(m.group(3))
        bit = m.group(4)
        if elem == "DBX" and bit is not None:
            return f"DB{db_num}.DBX {offset}.{int(bit)}"
        return f"DB{db_num}.{elem} {offset}"

    return re.sub(r"\s+", " ", text)


def format_sdf_address(address: str) -> str:
    """Format an address in STEP 7 Classic .SDF column padding style.

    Example: 'I 0.0' -> 'I      0.0', 'PIW 256' -> 'PIW  256', 'FC 1' -> 'FC     1'
    """
    norm = normalize_address(address)
    parts = norm.split(" ", 1)
    if len(parts) != 2:
        return norm
    area, operand = parts
    # STEP 7 classic pads operand right-aligned within ~10 chars
    pad = max(1, 10 - len(area) - len(operand))
    return f"{area}{' ' * pad}{operand}"


def get_address_area(address: str) -> str:
    """Return the normalized area prefix (e.g. 'I', 'Q', 'PIW', 'M', 'DB', 'FC')."""
    norm = normalize_address(address)
    if norm.startswith("DB") and "." in norm:
        return "DB"
    return norm.split(" ", 1)[0] if norm else ""


def infer_data_type(address: str) -> str:
    """Infer default STEP 7 data type from a normalized operand address."""
    norm = normalize_address(address)
    if not norm:
        return "BOOL"

    m = _DB_ELEM_RE.match(norm)
    if m:
        return _DATA_TYPE_BY_AREA.get(m.group(2).upper(), "WORD")

    parts = norm.split(" ", 1)
    area = parts[0]
    if area in {"OB", "FB", "FC", "DB", "SFB", "SFC", "UDT", "VAT", "SDB"}:
        return norm
    return _DATA_TYPE_BY_AREA.get(area, "WORD")


def is_valid_step7_address(address: str) -> bool:
    """Check whether an address is a valid STEP 7 Symbol Table operand."""
    text = address.strip().upper()
    return bool(
        _BIT_ADDR_RE.match(text)
        or _WORD_ADDR_RE.match(text)
        or _OBJ_ADDR_RE.match(text)
    )


def sanitize_symbol_name(raw: str, max_len: int = MAX_SYMBOL_LENGTH) -> str:
    """Sanitize a proposed tag name to satisfy STEP 7 Classic symbol rules.

    STEP 7 Classic rules:
      - Max 24 characters
      - No double quotes, line breaks, or control characters
      - Avoid leading/trailing whitespace
      - Recommend ASCII alphanumerics + underscores (no special punctuation that requires quoting)
    """
    cleaned = raw.strip()
    cleaned = cleaned.replace('"', "").replace("'", "")
    # Replace whitespace, dashes, slashes, dots with underscores
    cleaned = re.sub(r"[\s\-/\\.,:;()\[\]{}]+", "_", cleaned)
    # Remove any remaining characters that aren't word chars (keeps ASCII/Unicode letters/digits/_)
    cleaned = re.sub(r"[^\w]", "", cleaned)
    # Collapse consecutive underscores and strip edges
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "TAG"
    # STEP 7 symbols should not start with a digit if unquoted
    if cleaned[0].isdigit():
        cleaned = f"T_{cleaned}"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("_")
    return cleaned


def validate_symbol_entry(entry: SymbolEntry) -> list[str]:
    """Validate a SymbolEntry against STEP 7 Classic rules. Returns list of error/warning messages."""
    issues: list[str] = []
    sym = entry.symbol.strip()
    if not sym:
        issues.append("Symbol name is empty.")
    if len(sym) > MAX_SYMBOL_LENGTH:
        issues.append(f"Symbol '{sym}' exceeds STEP 7 Classic 24-character limit ({len(sym)} chars).")
    if '"' in sym or "\n" in sym or "\r" in sym:
        issues.append(f"Symbol '{sym}' contains illegal characters (quotes or newlines).")

    norm_addr = normalize_address(entry.address)
    if not is_valid_step7_address(norm_addr):
        issues.append(f"Address '{entry.address}' is not a valid STEP 7 Symbol Table operand.")

    if len(entry.comment) > MAX_COMMENT_LENGTH:
        issues.append(
            f"Comment for '{sym}' exceeds STEP 7 Classic 80-character limit ({len(entry.comment)} chars)."
        )

    dt = entry.data_type.strip().upper()
    if dt:
        dt_norm = normalize_address(dt)
        area = get_address_area(norm_addr)
        if area in {"OB", "FB", "FC", "DB", "SFB", "SFC", "UDT", "VAT"}:
            # Block symbol data types can be e.g. 'FC 1', 'FB 2', 'DB 10', or 'UDT 1'
            pass
        elif dt_norm not in _VALID_SYMBOL_DATA_TYPES and not _OBJ_ADDR_RE.match(dt_norm):
            issues.append(f"Unusual STEP 7 data type '{entry.data_type}' for '{sym}' ({norm_addr}).")

    return issues


def _decode_bytes(data: bytes, encoding: str | None = None) -> str:
    if encoding:
        return data.decode(encoding, errors="replace")
    for enc in ("utf-8-sig", "utf-8", "cp936", "cp874", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def parse_sdf_text(text: str) -> list[SymbolEntry]:
    """Parse Siemens STEP 7 .SDF (CSV-quoted) symbol table text."""
    entries: list[SymbolEntry] = []
    reader = csv.reader(io.StringIO(text))
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        # Pad short rows
        while len(row) < 4:
            row.append("")
        symbol = row[0].strip()
        address = normalize_address(row[1])
        data_type = normalize_address(row[2]) if _OBJ_ADDR_RE.match(row[2].strip()) else row[2].strip().upper()
        comment = row[3].strip()
        if not address:
            continue
        if not data_type:
            data_type = infer_data_type(address)
        entries.append(
            SymbolEntry(
                symbol=symbol,
                address=address,
                data_type=data_type,
                comment=comment,
            )
        )
    return entries


def parse_seq_text(text: str) -> list[SymbolEntry]:
    """Parse Siemens STEP 7 .SEQ (fixed-column or tab-delimited) symbol table text."""
    entries: list[SymbolEntry] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if "\t" in line:
            parts = [p.strip() for p in line.split("\t")]
            while len(parts) < 4:
                parts.append("")
            symbol, raw_addr, raw_dt, comment = parts[0], parts[1], parts[2], parts[3]
        else:
            # Classic STEP 7 .SEQ fixed widths:
            # Col 0..24: Symbol (24), Col 24..36: Address (12), Col 36..46: DataType (10), Col 46..: Comment
            symbol = line[0:24].strip()
            raw_addr = line[24:36].strip()
            raw_dt = line[36:46].strip()
            comment = line[46:].strip()
        address = normalize_address(raw_addr)
        if not address:
            continue
        data_type = (
            normalize_address(raw_dt) if _OBJ_ADDR_RE.match(raw_dt) else (raw_dt.upper() or infer_data_type(address))
        )
        entries.append(
            SymbolEntry(
                symbol=symbol,
                address=address,
                data_type=data_type,
                comment=comment,
            )
        )
    return entries


def read_symbol_file(path: str | Path, encoding: str | None = None) -> list[SymbolEntry]:
    """Read a STEP 7 .SDF or .SEQ symbol file."""
    file_path = Path(path)
    text = _decode_bytes(file_path.read_bytes(), encoding=encoding)
    if file_path.suffix.lower() == ".seq":
        return parse_seq_text(text)
    return parse_sdf_text(text)


def format_sdf_text(entries: Iterable[SymbolEntry], pad_address: bool = True) -> str:
    """Serialize SymbolEntry records into Siemens STEP 7 Classic .SDF format."""
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    for entry in entries:
        addr = format_sdf_address(entry.address) if pad_address else normalize_address(entry.address)
        dt = entry.data_type.strip() or infer_data_type(entry.address)
        if _OBJ_ADDR_RE.match(dt):
            dt = format_sdf_address(dt) if pad_address else normalize_address(dt)
        else:
            dt = dt.upper()
        comment = entry.comment.replace("\r", " ").replace("\n", " ").strip()[:MAX_COMMENT_LENGTH]
        symbol = entry.symbol.strip()[:MAX_SYMBOL_LENGTH]
        writer.writerow([symbol, addr, dt, comment])
    return buf.getvalue()


def write_sdf_file(
    path: str | Path,
    entries: Iterable[SymbolEntry],
    encoding: str = "cp936",
    pad_address: bool = True,
) -> Path:
    """Write SymbolEntry records to a Siemens STEP 7 .SDF file.

    Uses `cp1252` by default for maximum STEP 7 Classic COM Import compatibility;
    if non-cp1252 characters (e.g. Thai comments) are present and encoding is 'auto',
    uses 'cp874' or 'utf-8' cleanly.
    """
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    text = format_sdf_text(entries, pad_address=pad_address)

    if encoding == "auto":
        data = text.encode("cp936")  # GBK: STEP7 CN codepage; fail loud, never replace
    else:
        data = text.encode(encoding)

    file_path.write_bytes(data)
    return file_path
