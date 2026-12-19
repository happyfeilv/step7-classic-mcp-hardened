"""Pydantic data models for STEP 7 Classic MCP."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ProjectInfo(BaseModel):
    name: str
    log_path: str
    project_type: int | None = None
    comment: str = ""
    version: str = ""
    programs: list[str] = Field(default_factory=list)


class ProgramInfo(BaseModel):
    name: str
    log_path: str
    station_name: str = ""
    module_name: str = ""
    has_symbol_table: bool = False
    address_priority: int | None = None
    address_priority_label: str = ""


class BlockInfo(BaseModel):
    name: str
    block_type: str  # OB, FB, FC, DB, UDT, SFB, SFC, VAT, SDB
    concrete_type: int | None = None
    symbolic_name: str = ""
    language: str = ""
    size: int = 0
    author: str = ""
    family: str = ""
    header_name: str = ""
    header_version: str = ""
    comment: str = ""
    know_how_protected: bool = False
    is_encrypted: bool = False


class SymbolEntry(BaseModel):
    symbol: str = Field(..., description="Tag / Symbol name (max 24 chars in STEP 7 Classic)")
    address: str = Field(..., description="Normalized PLC operand address, e.g. 'I 0.0', 'Q 4.1', 'FC 1', 'DB 10'")
    data_type: str = Field(..., description="STEP 7 data type, e.g. 'BOOL', 'INT', 'WORD', 'FC 1', 'DB 10'")
    comment: str = Field(default="", description="Optional symbol comment (max 80 chars in STEP 7 Classic)")


class DbField(BaseModel):
    name: str
    data_type: str
    initial_value: str = ""
    comment: str = ""
    section: str = "STRUCT"


class ParsedBlock(BaseModel):
    block_type: str  # OB, FB, FC, DB, UDT
    block_number: int | None = None
    raw_identifier: str  # e.g. "FC 1" or '"MY_FC"'
    title: str = ""
    version: str = ""
    author: str = ""
    family: str = ""
    name_header: str = ""
    comment: str = ""
    is_instance_db: bool = False
    instance_of: str = ""
    inputs: list[DbField] = Field(default_factory=list)
    outputs: list[DbField] = Field(default_factory=list)
    in_outs: list[DbField] = Field(default_factory=list)
    statics: list[DbField] = Field(default_factory=list)
    temps: list[DbField] = Field(default_factory=list)
    db_fields: list[DbField] = Field(default_factory=list)
    called_blocks: list[str] = Field(default_factory=list)
    used_addresses: list[str] = Field(default_factory=list)
    network_count: int = 0
    raw_source: str = ""


class UsedAddressInfo(BaseModel):
    address: str
    area: str  # I, Q, M, PIW, PQW, DB, T, C
    inferred_data_type: str
    used_in_blocks: list[str] = Field(default_factory=list)
    occurrence_count: int = 0
    current_symbol: str = ""
    current_comment: str = ""


class PdfPageSummary(BaseModel):
    page_number: int  # 1-based
    score: int
    matched_keywords: list[str] = Field(default_factory=list)
    detected_addresses: list[str] = Field(default_factory=list)
    text_snippet: str = ""
    is_likely_scanned: bool = False


class PdfIoCandidate(BaseModel):
    address: str = Field(..., description="PLC address from wiring diagram (IEC or German, e.g. I 0.0, E0.0, Q 4.1, PIW 256)")
    symbol: str = Field(..., description="Proposed tag/symbol name")
    data_type: str = Field(default="", description="Optional data type; inferred from address if omitted")
    comment: str = Field(default="", description="Description from wiring diagram")
    device_tag: str = Field(default="", description="Electrical device tag e.g. -S101, -KM1, -B201")
    page_number: int | None = Field(default=None, description="1-based PDF page number")
    confidence: Literal["high", "medium", "low"] = "high"


class RenameAction(BaseModel):
    address: str
    old_symbol: str = ""
    new_symbol: str
    data_type: str
    old_comment: str = ""
    new_comment: str = ""
    status: Literal["create", "rename", "update_comment", "unchanged", "conflict"]
    used_in_plc: bool = False
    used_in_blocks: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class RenameDiffReport(BaseModel):
    total_candidates: int
    create_count: int
    rename_count: int
    update_comment_count: int
    unchanged_count: int
    conflict_count: int
    matched_used_plc_addresses: int
    unmapped_used_plc_addresses: list[str] = Field(default_factory=list)
    spare_pdf_addresses_not_in_plc: list[str] = Field(default_factory=list)
    actions: list[RenameAction] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
