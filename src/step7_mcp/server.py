"""FastMCP / MCPServer for Siemens STEP 7 Classic (SIMATIC Manager v5.x).

Provides tools to:
  - Auto-attach to the currently open project in SIMATIC Manager (no path typing needed!)
  - Read PLC projects, programs, blocks (OB/FB/FC/DB/UDT), and Symbol Tables via STEP 7 COM
  - Scan backup/uploaded PLC programs for all used I/O, M, DB, Timer, and Counter addresses
  - Inspect and parse PDF wiring diagrams (vector CAD & scanned schematics)
  - Preview (dry-run) and safely apply tag renames back into STEP 7 with automatic .SDF backup
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import threading
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer  # mcp >= 2.0
except ModuleNotFoundError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[assignment]

from . import __version__
from .awl_analyzer import build_used_address_inventory, parse_awl_file
from .com_bridge import Step7ComBridge
from .fork_tools import (
    detect_graph_source,
    parse_source_blocks,
    safe_source_name,
    verify_compiled_blocks,
)
from .models import ParsedBlock, PdfIoCandidate, SymbolEntry
from .open_project import detect_open_simatic_projects
from .pdf_wiring import (
    extract_io_candidates_heuristic,
    extract_page_text_layout,
    inspect_wiring_pdf,
    render_pdf_pages_to_images,
)
from .sdf_parser import get_address_area, read_symbol_file, write_sdf_file
from .tag_mapper import build_rename_plan, format_diff_markdown

GUIDED_COACH_INSTRUCTIONS = (
    "Siemens STEP 7 Classic (SIMATIC Manager v5.x) engineering MCP server.\n\n"
    "## Read the real PLC project first\n"
    "- If the user already opened their project in SIMATIC Manager, call "
    "`step7_attach_open_project` first or pass `project=''` to auto-detect it.\n"
    "- Inspect the real blocks, Symbol Table, and used addresses before judging logic or names.\n"
    "- Writes require a dry-run/precheck, explicit user approval, `confirm_apply=True`, "
    "and the content-bound `confirm_token` returned by the precheck.\n"
    "- Answer in the user's language. Structure engineering reviews with findings, "
    "evidence, risks, and test steps.\n"
    "- Never advise bypassing E-Stop, safety relays, interlocks, or hardware limits. "
    "This server never downloads to a PLC."
)

mcp = MCPServer(
    "step7-classic-mcp",
    version=__version__,
    instructions=GUIDED_COACH_INSTRUCTIONS,
)

_bridge = Step7ComBridge()

# Remembers the last attached/explicit project & program within this MCP server session
_active_context: dict[str, str] = {
    "project": "",
    "project_name": "",
    "project_path": "",
    "program": "",
}
_context_lock = threading.Lock()
_write_lock = threading.Lock()


def _confirm_token(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:32]


def _try_detect_open_project_ref() -> tuple[str, str, str] | None:
    """Detect the currently open project in SIMATIC Manager and return (ref, name, path)."""
    try:
        registered = _bridge.list_projects()
    except Exception:
        registered = []
    scan = detect_open_simatic_projects(registered_projects=registered)
    if not scan.open_projects:
        return None
    primary = scan.open_projects[0]
    ref = primary.matched_registered_name or primary.project_path or primary.project_name
    return (ref, primary.project_name, primary.project_path)


def _resolve_project(project: str = "", program: str = "", required: bool = True) -> tuple[str, str]:
    with _context_lock:
        return _resolve_project_locked(project, program, required)


def _resolve_project_locked(project: str = "", program: str = "", required: bool = True) -> tuple[str, str]:
    """Resolve target STEP 7 project & program.

    Priority when `project` is omitted:
      1. Live currently open project window in SIMATIC Manager (S7tgtopx.exe)
      2. Last attached project in this MCP session
    """
    proj_ref = project.strip()
    prog_ref = program.strip()

    if proj_ref:
        if proj_ref != _active_context["project"]:
            _active_context["project"] = proj_ref
            _active_context["program"] = prog_ref
        elif prog_ref:
            _active_context["program"] = prog_ref
        return proj_ref, prog_ref or _active_context["program"]

    detected = _try_detect_open_project_ref()
    if detected:
        ref, name, path = detected
        # If the engineer switched to a different project in SIMATIC Manager, reset cached program
        if ref != _active_context["project"]:
            _active_context["program"] = ""
        _active_context["project"] = ref
        _active_context["project_name"] = name
        _active_context["project_path"] = path
        if prog_ref:
            _active_context["program"] = prog_ref
        return ref, prog_ref or _active_context["program"]

    if _active_context["project"]:
        return _active_context["project"], prog_ref or _active_context["program"]

    if required:
        raise ValueError(
            "No STEP 7 project specified and no open project was detected in SIMATIC Manager (S7tgtopx.exe). "
            "Open your project in STEP 7 Classic first, or pass the project name / .s7p path."
        )
    return "", prog_ref


def _load_blocks_from_dir(awl_dir: Path) -> list[ParsedBlock]:
    blocks: list[ParsedBlock] = []
    for path in sorted(awl_dir.glob("*.awl")) + sorted(awl_dir.glob("*.stl")):
        blocks.extend(parse_awl_file(path))
    return blocks


def _load_existing_symbols(project: str = "", program: str = "", sdf_file: str = "") -> list[SymbolEntry]:
    if sdf_file:
        return read_symbol_file(sdf_file)
    if project:
        _, symbols = _bridge.export_symbol_table(project=project, program=program)
        return symbols
    return []


# ---------------------------------------------------------------------------
# 1. STEP 7 Classic Discovery, Health & Auto-Attach to Open Project
# ---------------------------------------------------------------------------


@mcp.tool()
def step7_health_check() -> dict[str, Any]:
    """Check 32-bit COM connectivity to Siemens STEP 7 Classic (Simatic.Simatic.1)."""
    return _bridge.ping()


@mcp.tool()
def step7_attach_open_project(program: str = "") -> dict[str, Any]:
    """Automatically detect and attach to the project currently open in SIMATIC Manager.

    Just open STEP 7 Classic (SIMATIC Manager) and open your PLC project — this tool
    detects the open project window, attaches to it, and summarizes its programs,
    OB/FB/FC/DB block counts, and Symbol Table status.
    """
    registered = _bridge.list_projects()
    scan = detect_open_simatic_projects(registered_projects=registered)

    if not scan.simatic_manager_running:
        return {
            "attached": False,
            "simatic_manager_running": False,
            "message": "SIMATIC Manager (S7tgtopx.exe) is not currently running. Open STEP 7 Classic and open your project, then try again.",
        }

    if not scan.open_projects:
        return {
            "attached": False,
            "simatic_manager_running": True,
            "window_titles": scan.window_titles,
            "message": "SIMATIC Manager is running, but no open project window was detected. Open a project inside SIMATIC Manager and try again.",
        }

    primary = scan.open_projects[0]
    proj_ref = primary.matched_registered_name or primary.project_path or primary.project_name
    proj_name, proj_path, programs = _bridge.list_programs(proj_ref)

    selected_program = program.strip() or (programs[0].name if programs else "")
    _active_context["project"] = proj_ref
    _active_context["project_name"] = proj_name or primary.project_name
    _active_context["project_path"] = proj_path or primary.project_path
    _active_context["program"] = selected_program

    block_counts: dict[str, int] = {}
    symbol_count: int | None = None
    if programs:
        try:
            blocks = _bridge.list_blocks(project=proj_ref, program=selected_program)
            block_counts = dict(Counter(b.block_type for b in blocks))
        except Exception:
            pass
        try:
            _, syms = _bridge.export_symbol_table(project=proj_ref, program=selected_program)
            symbol_count = len(syms)
        except Exception:
            pass

    return {
        "attached": True,
        "simatic_manager_running": True,
        "project_name": _active_context["project_name"],
        "project_path": _active_context["project_path"],
        "detected_window_title": primary.raw_window_title,
        "selected_program": selected_program,
        "programs": [p.model_dump() for p in programs],
        "block_counts": block_counts,
        "symbol_count": symbol_count,
        "other_open_projects": [
            {"project_name": p.project_name, "project_path": p.project_path}
            for p in scan.open_projects[1:]
        ],
    }


@mcp.tool()
def step7_list_projects() -> list[dict[str, Any]]:
    """List STEP 7 Classic projects currently registered in SIMATIC Manager."""
    return [p.model_dump() for p in _bridge.list_projects()]


@mcp.tool()
def step7_list_programs(project: str = "") -> dict[str, Any]:
    """List S7 programs inside a STEP 7 Classic project.

    Args:
        project: Optional registered project name or .s7p path. Leave empty to auto-detect the open SIMATIC Manager project.
    """
    proj_ref, _ = _resolve_project(project)
    proj_name, proj_path, programs = _bridge.list_programs(proj_ref)
    return {
        "project_name": proj_name,
        "project_path": proj_path,
        "programs": [p.model_dump() for p in programs],
    }


# ---------------------------------------------------------------------------
# 2. Reading PLC Blocks (OB, FB, FC, DB, UDT) & Used Address Scanner
# ---------------------------------------------------------------------------


@mcp.tool()
def step7_list_blocks(
    project: str = "",
    program: str = "",
    block_types: list[str] | None = None,
) -> dict[str, Any]:
    """List PLC blocks (OB, FB, FC, DB, UDT, SFB, SFC, VAT) in a STEP 7 Classic program.

    Args:
        project: Optional project name or .s7p path. Leave empty to auto-detect the open SIMATIC Manager project.
        program: Optional S7 program name (defaults to the active/first S7 program).
        block_types: Optional filter list, e.g. ["OB", "FB", "FC", "DB"].
    """
    proj_ref, prog_ref = _resolve_project(project, program)
    blocks = _bridge.list_blocks(project=proj_ref, program=prog_ref, block_types=block_types)
    return {
        "project": proj_ref,
        "program": prog_ref,
        "block_count": len(blocks),
        "blocks": [b.model_dump() for b in blocks],
    }


@mcp.tool()
def step7_read_block(
    block_name: str,
    project: str = "",
    program: str = "",
    absolute_addresses: bool = False,
    include_raw_source: bool = True,
) -> dict[str, Any]:
    """Export and parse a specific STEP 7 Classic block (OB, FB, FC, DB, UDT).

    Returns parsed interface declarations (inputs/outputs/statics/temps/DB fields),
    called blocks, used PLC addresses, and optionally the full AWL/STL source text.

    Args:
        block_name: Block identifier (e.g. 'FB1', 'FC 10', 'DB20', 'OB1') or symbolic name.
        project: Optional project name or .s7p path. Leave empty to auto-detect the open SIMATIC Manager project.
        program: Optional S7 program name.
        absolute_addresses: If True, export with absolute operands (I 0.0) instead of symbolic names.
        include_raw_source: Include the full exported .AWL source code in the response.
    """
    proj_ref, prog_ref = _resolve_project(project, program)
    awl_path = _bridge.export_block_source(
        project=proj_ref,
        block_name=block_name,
        program=prog_ref,
        absolute_addresses=absolute_addresses,
    )
    parsed = parse_awl_file(awl_path)
    if not parsed:
        return {
            "project": proj_ref,
            "exported_file": str(awl_path),
            "warning": "Block exported but no AWL block body could be parsed (check Know-How Protection).",
            "raw_source": awl_path.read_text(encoding="cp936", errors="replace") if include_raw_source else "",
        }

    data = parsed[0].model_dump()
    if not include_raw_source:
        data.pop("raw_source", None)
    data["project"] = proj_ref
    data["exported_file"] = str(awl_path)
    return data


@mcp.tool()
def step7_get_program_structure(project: str = "", program: str = "") -> dict[str, Any]:
    """Export and read the STEP 7 call hierarchy / program structure.

    Args:
        project: Optional project name or .s7p path. Leave empty to auto-detect the open SIMATIC Manager project.
        program: Optional S7 program name.
    """
    proj_ref, prog_ref = _resolve_project(project, program)
    out_file = _bridge.export_program_structure(project=proj_ref, program=prog_ref)
    text = out_file.read_text(encoding="cp936", errors="replace") if out_file.exists() else ""
    return {
        "project": proj_ref,
        "output_file": str(out_file),
        "structure_text": text,
    }


@mcp.tool()
def step7_scan_used_addresses(
    project: str = "",
    program: str = "",
    awl_directory: str = "",
    sdf_file: str = "",
    areas: list[str] | None = None,
) -> dict[str, Any]:
    """Scan PLC blocks to inventory all used addresses (I, Q, PIW, PQW, M, DB, T, C).

    Ideal for backup/uploaded PLC programs that have no Symbol Table: discovers every
    I/O and memory operand used in OB/FB/FC blocks and cross-references which blocks use them.
    If both `project` and `awl_directory` are empty, auto-detects the open SIMATIC Manager project.

    Args:
        project: Optional project name or .s7p path (auto-detects open SIMATIC Manager project if omitted).
        program: Optional S7 program name.
        awl_directory: Optional offline directory containing exported .awl/.stl files.
        sdf_file: Optional offline .sdf/.seq symbol file to annotate current symbols.
        areas: Optional area filter, e.g. ["I", "Q", "IW", "QW", "PIW", "PQW"] for I/O only.
    """
    skipped_blocks: list[dict[str, Any]] = []
    resolved_proj = ""
    resolved_prog = program

    if awl_directory:
        parsed_blocks = _load_blocks_from_dir(Path(awl_directory))
        export_dir = awl_directory
        if project:
            resolved_proj, resolved_prog = _resolve_project(project, program)
    else:
        resolved_proj, resolved_prog = _resolve_project(project, program)
        export_res = _bridge.export_all_blocks_source(
            project=resolved_proj,
            program=resolved_prog,
            block_types=["OB", "FB", "FC", "DB"],
            absolute_addresses=True,
        )
        export_dir = export_res["output_dir"]
        skipped_blocks = export_res.get("skipped", [])
        parsed_blocks = _load_blocks_from_dir(Path(export_dir))

    existing_symbols = _load_existing_symbols(project=resolved_proj, program=resolved_prog, sdf_file=sdf_file)
    area_set = {a.upper().strip() for a in areas} if areas else None
    inventory = build_used_address_inventory(parsed_blocks, existing_symbols=existing_symbols, areas=area_set)

    unnamed_count = sum(1 for item in inventory if not item.current_symbol)
    return {
        "project": resolved_proj,
        "awl_directory": export_dir,
        "blocks_parsed": len(parsed_blocks),
        "skipped_blocks": skipped_blocks,
        "total_used_addresses": len(inventory),
        "unnamed_addresses": unnamed_count,
        "addresses": [item.model_dump() for item in inventory],
    }


# ---------------------------------------------------------------------------
# 3. Reading Symbol Table (Tags)
# ---------------------------------------------------------------------------


@mcp.tool()
def step7_get_symbol_table(
    project: str = "",
    program: str = "",
    sdf_file: str = "",
    filter_area: str = "",
    search: str = "",
) -> dict[str, Any]:
    """Read the STEP 7 Classic Symbol Table (from open SIMATIC Manager project, named project, or .SDF/.SEQ file).

    Args:
        project: Optional project name or .s7p path. Leave empty to auto-detect the open SIMATIC Manager project.
        program: Optional S7 program name.
        sdf_file: Optional path to an existing .sdf or .seq file (offline mode).
        filter_area: Optional area prefix filter (e.g. 'I', 'Q', 'M', 'FC', 'FB', 'DB', 'PIW').
        search: Optional substring filter matched against symbol, address, or comment.
    """
    resolved_proj = ""
    if sdf_file:
        source_file = str(sdf_file)
        entries = read_symbol_file(sdf_file)
    else:
        resolved_proj, resolved_prog = _resolve_project(project, program)
        out_path, entries = _bridge.export_symbol_table(project=resolved_proj, program=resolved_prog)
        source_file = str(out_path)

    filtered = entries
    if filter_area.strip():
        target_area = filter_area.strip().upper()
        filtered = [e for e in filtered if get_address_area(e.address) == target_area]
    if search.strip():
        q = search.strip().lower()
        filtered = [
            e
            for e in filtered
            if q in e.symbol.lower() or q in e.address.lower() or q in e.comment.lower()
        ]

    return {
        "project": resolved_proj,
        "source_file": source_file,
        "total_symbols": len(entries),
        "returned_symbols": len(filtered),
        "symbols": [e.model_dump() for e in filtered],
    }


# ---------------------------------------------------------------------------
# 4. PDF Wiring Diagram Analysis
# ---------------------------------------------------------------------------


@mcp.tool()
def wiring_pdf_inspect(pdf_path: str, min_score: int = 1, max_pages: int | None = None) -> dict[str, Any]:
    """Scan a wiring diagram PDF to find pages containing Siemens S7 PLC I/O modules.

    Detects hardware keywords (SM321, SM322, SM331, 6ES7, DI/DO/AI/AO), IEC & German
    addresses (I0.0/Q0.0/E0.0/A0.0/PIW/PEW), and flags scanned pages that need visual OCR.
    """
    return inspect_wiring_pdf(pdf_path=pdf_path, min_score=min_score, max_pages=max_pages)


@mcp.tool()
def wiring_pdf_render_pages(
    pdf_path: str,
    pages: list[int],
    dpi: int = 200,
    output_dir: str = "",
) -> list[dict[str, Any]]:
    """Render specific 1-based wiring diagram PDF pages to high-DPI PNG images.

    Use this for complex visual schematics or scanned PDFs so a multimodal AI can read
    exact PLC channel addresses, device tags (-S101, -KM1), and wire descriptions.
    """
    return render_pdf_pages_to_images(
        pdf_path=pdf_path,
        pages=pages,
        dpi=dpi,
        output_dir=output_dir or None,
    )


@mcp.tool()
def wiring_pdf_extract_layout(pdf_path: str, pages: list[int]) -> list[dict[str, Any]]:
    """Extract spatially ordered text lines (sorted by row Y then X) from CAD/EPLAN PDF pages."""
    return extract_page_text_layout(pdf_path=pdf_path, pages=pages)


@mcp.tool()
def wiring_pdf_extract_io_candidates(
    pdf_path: str,
    pages: list[int] | None = None,
    include_area_prefix: bool = True,
) -> dict[str, Any]:
    """Heuristically extract PLC I/O tag candidates from tabular vector CAD wiring diagrams.

    Returns a list of candidate mappings ready to inspect, refine, and pass into
    `step7_preview_tag_rename`.
    """
    candidates = extract_io_candidates_heuristic(
        pdf_path=pdf_path,
        pages=pages,
        include_area_prefix=include_area_prefix,
    )
    return {
        "pdf_path": pdf_path,
        "candidate_count": len(candidates),
        "candidates": [c.model_dump() for c in candidates],
    }


# ---------------------------------------------------------------------------
# 5. Safe Tag Renaming (Dry-Run Preview + Backup & Apply)
# ---------------------------------------------------------------------------


@mcp.tool()
def step7_preview_tag_rename(
    candidates: list[PdfIoCandidate],
    project: str = "",
    program: str = "",
    sdf_file: str = "",
    awl_directory: str = "",
    include_page_ref_in_comment: bool = True,
    auto_sanitize: bool = True,
    auto_resolve_collisions: bool = True,
    preserve_unmatched_existing: bool = True,
) -> dict[str, Any]:
    """Dry-run preview of renaming/adding STEP 7 tags from PDF wiring diagram candidates.

    Validates STEP 7 Classic limits (24-char symbols, 80-char comments, unique names),
    normalizes German (E/A/PEW) to IEC (I/Q/PIW) addresses, and optionally cross-checks
    against used addresses in the PLC blocks. Makes NO modifications to the project.
    If `project` and `sdf_file` are empty, automatically checks for an open SIMATIC Manager project.

    Args:
        candidates: List of proposed tag mappings (address, symbol, optional data_type, comment, device_tag, page_number).
        project: Optional live STEP 7 project name or .s7p path (auto-detects open project if omitted).
        program: Optional S7 program name.
        sdf_file: Optional offline .sdf/.seq file for current Symbol Table.
        awl_directory: Optional directory of exported .awl files for PLC cross-checking.
        include_page_ref_in_comment: Prefix comments with '[P.<page>]' when page_number is provided.
        auto_sanitize: Automatically clean illegal chars and enforce 24-char max length.
        auto_resolve_collisions: Automatically append _1/_2 suffix if two addresses get the same symbol name.
        preserve_unmatched_existing: Keep existing symbols (such as OB/FB/FC/DB/M) not in candidates.
    """
    parsed_candidates = [
        c if isinstance(c, PdfIoCandidate) else PdfIoCandidate(**c) for c in candidates
    ]
    resolved_proj, resolved_prog = (
        ("", program) if sdf_file else _resolve_project(project, program, required=False)
    )
    existing_symbols = _load_existing_symbols(project=resolved_proj, program=resolved_prog, sdf_file=sdf_file)

    used_addrs = []
    if awl_directory:
        blocks = _load_blocks_from_dir(Path(awl_directory))
        used_addrs = build_used_address_inventory(blocks, existing_symbols=existing_symbols)

    report, merged = build_rename_plan(
        candidates=parsed_candidates,
        existing_symbols=existing_symbols,
        used_addresses=used_addrs,
        include_page_ref_in_comment=include_page_ref_in_comment,
        auto_sanitize=auto_sanitize,
        auto_resolve_collisions=auto_resolve_collisions,
        preserve_unmatched_existing=preserve_unmatched_existing,
    )
    return {
        "project": resolved_proj,
        "report": report.model_dump(),
        "markdown_summary": format_diff_markdown(report),
        "merged_symbol_count": len(merged),
    }


@mcp.tool()
def step7_apply_tag_renames(
    candidates: list[PdfIoCandidate],
    project: str = "",
    program: str = "",
    sdf_file: str = "",
    output_sdf_path: str = "",
    import_mode: str = "overwrite_operand",
    include_page_ref_in_comment: bool = True,
    auto_sanitize: bool = True,
    auto_resolve_collisions: bool = True,
    preserve_unmatched_existing: bool = True,
    switch_to_symbolic_priority: bool = False,
    confirm_apply: bool = False,
    confirm_token: str = "",
    confirm_symbolic_priority: bool = False,
) -> dict[str, Any]:
    """Apply validated tag renames into a STEP 7 Classic project (or write an importable .SDF file).

    SAFETY GUARDS:
      1. Requires `confirm_apply=True` (otherwise returns dry-run preview without modifying anything).
      2. Refuses to apply if any unresolved conflicts exist in the diff report.
      3. Automatically exports a timestamped backup .SDF before importing into STEP 7 Classic.

    Args:
        candidates: List of proposed tag mappings (address, symbol, optional data_type, comment, device_tag, page_number).
        project: Optional live STEP 7 project name or .s7p path (auto-detects open SIMATIC Manager project if omitted and no output_sdf_path).
        program: Optional S7 program name.
        sdf_file: Optional existing .sdf file (used as base when running offline without `project`).
        output_sdf_path: Optional path to also save the generated .SDF file.
        import_mode: 'overwrite_operand' (recommended for renaming by address), 'overwrite_name', or 'insert'.
        include_page_ref_in_comment: Prefix comments with '[P.<page>]'.
        auto_sanitize: Enforce STEP 7 Classic 24-char & character rules automatically.
        auto_resolve_collisions: Resolve duplicate symbol names automatically.
        preserve_unmatched_existing: Preserve untouched existing symbols.
        switch_to_symbolic_priority: Optionally set BlockContainer AddressPriority to Symbolic (3) after import.
        confirm_apply: MUST be True to actually write to STEP 7 or disk.
    """
    parsed_candidates = [
        c if isinstance(c, PdfIoCandidate) else PdfIoCandidate(**c) for c in candidates
    ]
    # If output_sdf_path is provided without project, stay offline unless project explicitly passed
    if project:
        resolved_proj, resolved_prog = _resolve_project(project, program, required=True)
    elif output_sdf_path:
        resolved_proj, resolved_prog = "", program
    else:
        resolved_proj, resolved_prog = _resolve_project("", program, required=True)

    existing_symbols = _load_existing_symbols(project=resolved_proj, program=resolved_prog, sdf_file=sdf_file)

    report, merged = build_rename_plan(
        candidates=parsed_candidates,
        existing_symbols=existing_symbols,
        include_page_ref_in_comment=include_page_ref_in_comment,
        auto_sanitize=auto_sanitize,
        auto_resolve_collisions=auto_resolve_collisions,
        preserve_unmatched_existing=preserve_unmatched_existing,
    )

    token = _confirm_token({
        "tool": "apply_tag_renames", "project": resolved_proj, "program": resolved_prog,
        "candidates": [c.model_dump() for c in parsed_candidates],
        "existing": [s.model_dump() for s in existing_symbols],
        "import_mode": import_mode, "output_sdf_path": output_sdf_path,
        "switch": switch_to_symbolic_priority,
    })
    if import_mode != "overwrite_operand":
        return {"applied": False, "project": resolved_proj, "program": resolved_prog,
                "reason": "Rename plan is built for overwrite_operand only; other import_mode values would duplicate symbols."}
    if switch_to_symbolic_priority and confirm_apply and not confirm_symbolic_priority:
        return {"applied": False, "project": resolved_proj, "program": resolved_prog,
                "reason": "switch_to_symbolic_priority changes global AddressPriority; pass confirm_symbolic_priority=True separately."}
    if not confirm_apply:
        return {
            "applied": False,
            "project": resolved_proj,
            "program": resolved_prog,
            "confirm_token": token,
            "reason": "Safety guard: confirm_apply is False. Review markdown_summary and re-run with confirm_apply=True and this confirm_token.",
            "report": report.model_dump(),
            "markdown_summary": format_diff_markdown(report),
        }
    if resolved_proj and (not project or not program):
        return {"applied": False, "project": resolved_proj, "program": resolved_prog,
                "reason": "Write requires explicit project AND program (no auto-attach/first-program for writes)."}
    if confirm_token != token:
        return {"applied": False, "project": resolved_proj, "program": resolved_prog,
                "reason": "confirm_token mismatch: preview content/target changed since precheck. Re-run precheck."}

    if report.conflict_count > 0:
        return {
            "applied": False,
            "project": resolved_proj,
            "reason": f"Aborted: {report.conflict_count} unresolved conflict(s) found. Fix conflicts before applying.",
            "report": report.model_dump(),
            "markdown_summary": format_diff_markdown(report),
        }

    result: dict[str, Any] = {
        "applied": False,
        "project": resolved_proj,
        "merged_symbol_count": len(merged),
        "report": report.model_dump(),
        "markdown_summary": format_diff_markdown(report),
    }

    if output_sdf_path:
        saved = write_sdf_file(output_sdf_path, merged, encoding="auto", pad_address=True)
        result["exported_sdf_path"] = str(saved)

    if resolved_proj:
        com_res = _bridge.import_symbol_table(
            project=resolved_proj,
            entries=merged,
            program=resolved_prog,
            import_mode=import_mode,
        )
        result["step7_import"] = com_res
        if switch_to_symbolic_priority:
            result["address_priority"] = _bridge.set_address_priority(
                project=resolved_proj,
                symbolic=True,
                program=resolved_prog,
            )
    result["applied"] = True
    return result


# ---------------------------------------------------------------------------
# 5b. Fork additions (2026-12-12): backup / export / import+compile /
#     symbol-table file import. Upstream 15 tools above are unchanged.
#     Never downloads to a PLC.
# ---------------------------------------------------------------------------


@mcp.tool()
def step7_backup_project(project: str = "", backup_root: str = "") -> dict[str, Any]:
    """[fork] Copy a STEP 7 project folder to a timestamped backup directory.

    Args:
        project: Project folder, .s7p path, or registered project name.
            Leave empty to use the open/attached project.
        backup_root: Optional parent folder for the backup (default: next
            to the project folder). Backup name: <project>_backup_<timestamp>.
    """
    proj_ref, _ = _resolve_project(project)
    return _bridge.backup_project(proj_ref, backup_root=backup_root or None)


@mcp.tool()
def step7_export_program_source(
    project: str = "",
    program: str = "",
    output_dir: str = "",
    block_types: list[str] | None = None,
) -> dict[str, Any]:
    """[fork] Export every user block of a program to individual .awl files.

    Returns the exported/skipped lists with counts. Read-only.
    """
    proj_ref, prog_ref = _resolve_project(project, program)
    result = _bridge.export_all_blocks_source(
        project=proj_ref,
        program=prog_ref,
        output_dir=output_dir or None,
        block_types=block_types,
    )
    result["exported_count"] = len(result.get("exported", []))
    result["skipped_count"] = len(result.get("skipped", []))
    return result


@mcp.tool()
def step7_import_source_compile(
    source_file: str,
    project: str = "",
    program: str = "",
    confirm_apply: bool = False,
    confirm_token: str = "",
    confirm_interface_change: bool = False,
) -> dict[str, Any]:
    """[fork] Import an AWL/STL source file into a program and compile it.

    Safety: with confirm_apply=False (default) only a precheck runs (parse
    block declarations, GRAPH detection) and nothing is written. With
    confirm_apply=True the source is added via Sources.AddManySources and
    Compile()d, then every declared block is exported back (GenerateSource)
    and verified from that readback evidence.

    COM Compile() returning OK does NOT prove success and returns no error
    count, so `verified` is decided only by the readback: block exists,
    export non-empty, source TITLE texts present in the readback.
    S7-GRAPH sources cannot be compiled via COM and are rejected up front
    (use the GUI / .gr7 route). Never downloads to a PLC. Test on a project
    copy first; back up with step7_backup_project before writing.
    """
    proj_ref, prog_ref = _resolve_project(project, program)
    src_path = Path(source_file)
    if not src_path.is_file():
        raise ValueError(f"Source file does not exist: {source_file}")
    # STEP 7 sources are system-codepage text (GBK on Chinese Windows);
    # decode leniently for parsing declarations/TITLEs.
    raw = src_path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    expected = parse_source_blocks(text)
    _names = [b["name"] for b in expected]
    if len(_names) != len(set(_names)):
        return {"applied": False, "verified": False, "project": proj_ref, "program": prog_ref,
                "reason": f"Duplicate block declarations in source: {_names}; nothing was written."}
    precheck: dict[str, Any] = {
        "project": proj_ref,
        "program": prog_ref,
        "source_file": str(src_path),
        "requested_source_name": src_path.stem,
        "source_name": safe_source_name(src_path.stem),
        "declared_blocks": expected,
        "is_graph": detect_graph_source(text, src_path.name),
    }
    precheck["confirm_token"] = _confirm_token({
        "tool": "import_source_compile", "project": proj_ref, "program": prog_ref,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
    })
    if precheck["is_graph"]:
        return {
            **precheck,
            "applied": False,
            "verified": False,
            "reason": "S7-GRAPH source: COM cannot compile GRAPH blocks. "
            "Compile via SIMATIC Manager GUI / .gr7 route instead; nothing was written.",
        }
    if not expected:
        return {
            **precheck,
            "applied": False,
            "verified": False,
            "reason": "No block declarations (FUNCTION_BLOCK/FUNCTION/ORGANIZATION_BLOCK/"
            "DATA_BLOCK/TYPE) found in source; nothing was written.",
        }
    if not confirm_apply:
        return {
            **precheck,
            "applied": False,
            "verified": False,
            "reason": "Safety guard: confirm_apply is False. Precheck only; "
            "re-run with confirm_apply=True and confirm_token to import and compile.",
        }
    if not project or not program:
        return {**precheck, "applied": False, "verified": False,
                "reason": "Write requires explicit project AND program (no auto-attach/first-program for writes)."}
    if confirm_token != precheck["confirm_token"]:
        return {**precheck, "applied": False, "verified": False,
                "reason": "confirm_token mismatch: source/target changed since precheck. Re-run precheck."}

    worker = _bridge.import_source_compile(
        project=proj_ref,
        program=prog_ref,
        source_file=src_path,
        expected_blocks=[b["name"] for b in expected],
    )
    readbacks: dict[str, str | None] = {}
    before: dict[str, dict[str, Any]] = {}
    after: dict[str, dict[str, Any]] = {}
    for rb in worker.get("readbacks", []):
        fp = rb.get("file_path")
        if fp and Path(fp).is_file():
            rb_raw = Path(fp).read_bytes()
            try:
                readbacks[rb["name"]] = rb_raw.decode("utf-8")
            except UnicodeDecodeError:
                readbacks[rb["name"]] = rb_raw.decode("gbk", errors="replace")
        else:
            readbacks[rb["name"]] = None
        if rb.get("before"):
            before[rb["name"]] = rb["before"]
        if rb.get("after"):
            after[rb["name"]] = rb["after"]
    before_texts: dict[str, str | None] = {}
    for rb in worker.get("readbacks", []):
        bf = rb.get("before_file")
        if bf and Path(bf).is_file():
            _raw = Path(bf).read_bytes()
            try:
                before_texts[rb["name"]] = _raw.decode("utf-8")
            except UnicodeDecodeError:
                before_texts[rb["name"]] = _raw.decode("gbk", errors="replace")
    verification = verify_compiled_blocks(expected, readbacks, before, after, before_texts)
    if worker.get("compile_error"):
        verification["verified"] = False
    _vlog = str(worker.get("verb_log_tail") or "")
    if any(("error" in ln.lower() or "fehler" in ln.lower()) and "0 error" not in ln.lower()
           and "no error" not in ln.lower() for ln in _vlog.splitlines()):
        verification["verified"] = False
        verification.setdefault("verb_log_errors", True)
    _compile_error = worker.get("compile_error")
    return {
        **precheck,
        # A worker error (add/find/compile/save) is never reported as a
        # successful apply. Compile may already have changed a block before
        # a later Save failure, so flag that partial state explicitly and
        # let the readback in this result show the actual block content.
        "applied": not _compile_error,
        "partial_apply_possible": bool(_compile_error),
        "stage": worker.get("stage"),
        "verified": verification["verified"],
        "verification": verification,
        "compile_return": worker.get("compile_return"),
        "compile_error": _compile_error,
        "source_name": worker.get("source_name") or safe_source_name(src_path.stem),
        "added_source_name": worker.get("added_source_name"),
        "project_name": worker.get("project_name"),
        "project_path": worker.get("project_path"),
        "program_name": worker.get("program_name"),
        "readbacks": worker.get("readbacks", []),
        "verb_log_tail": worker.get("verb_log_tail"),
        "note": "verified is decided by GenerateSource readback evidence only; "
        "COM Compile() OK alone is not proof of success.",
    }


@mcp.tool()
def step7_import_symbol_table(
    sdf_file: str,
    project: str = "",
    program: str = "",
    confirm_apply: bool = False,
    import_mode: str = "overwrite_operand",
    confirm_token: str = "",
) -> dict[str, Any]:
    """[fork] Import an existing .sdf symbol table file into a program.

    Safety: confirm_apply=False (default) only prechecks the file. With
    confirm_apply=True the current symbol table is first exported to a
    timestamped backup .sdf, then the file is imported.
    Chinese comments in the .sdf must be GBK-encoded (STEP 7 reads the
    Windows system codepage; UTF-8 Chinese will garble).
    import_mode: insert | overwrite_name | overwrite_operand (default).
    """
    proj_ref, prog_ref = _resolve_project(project, program)
    src_path = Path(sdf_file)
    if not src_path.is_file():
        raise ValueError(f"SDF file does not exist: {sdf_file}")
    entries = read_symbol_file(src_path)
    precheck: dict[str, Any] = {
        "project": proj_ref,
        "program": prog_ref,
        "sdf_file": str(src_path),
        "entry_count": len(entries),
        "import_mode": import_mode,
        "encoding_note": "Chinese comments must be GBK-encoded in the .sdf.",
    }
    if import_mode not in {"insert", "overwrite_name", "overwrite_operand"}:
        return {**precheck, "applied": False, "reason": f"Invalid import_mode: {import_mode}"}
    precheck["confirm_token"] = _confirm_token({
        "tool": "import_symbol_table", "project": proj_ref, "program": prog_ref,
        "sdf_sha256": hashlib.sha256(src_path.read_bytes()).hexdigest(), "import_mode": import_mode,
    })
    if not confirm_apply:
        return {
            **precheck,
            "applied": False,
            "reason": "Safety guard: confirm_apply is False. Precheck only; "
            "re-run with confirm_apply=True and confirm_token to back up and import.",
        }
    if not project or not program:
        return {**precheck, "applied": False,
                "reason": "Write requires explicit project AND program (no auto-attach/first-program for writes)."}
    if confirm_token != precheck["confirm_token"]:
        return {**precheck, "applied": False,
                "reason": "confirm_token mismatch: file/target changed since precheck. Re-run precheck."}
    result = _bridge.import_symbol_table_file(
        project=proj_ref,
        program=prog_ref,
        sdf_file=src_path,
        import_mode=import_mode,
    )
    return {**precheck, "applied": True, "step7_import": result}


# ---------------------------------------------------------------------------
# 6. Guided MCP Prompt for Backup PLC + PDF Wiring Diagram Tag Recovery
# ---------------------------------------------------------------------------


@mcp.prompt()
def step7_guided_coach_review(focus_topic: str = "", project_path: str = "") -> str:
    """Structured engineering review prompt."""
    attach_line = (
        f'Inspect STEP 7 Classic project `{project_path}`'
        if project_path
        else "Call `step7_attach_open_project()` to attach to the project currently open in SIMATIC Manager"
    )
    focus_line = f" with special focus on: {focus_topic}" if focus_topic.strip() else ""
    return f"""{attach_line}{focus_line}.

Steps:
1. Read the real project first: `step7_list_blocks`, `step7_get_symbol_table`, `step7_get_program_structure`, and `step7_read_block` on the key OB/FB/FC/DB blocks.
2. Answer in the user's language using a structured engineering review layout:
   - Opening Summary (blocks inspected, readiness status, 3-part roadmap)
   - Section 1: จุดที่ควรแก้ไขในโปรแกรม (per-block severity, `| จุด | สิ่งที่พบ | ข้อเสนอแนะ |` table, exact STL/AWL/Tag snippets, safety warnings)
   - Section 2: สิ่งที่ควรเพิ่มในโปรแกรม (priority table)
   - Section 3: แผนทดสอบ & ขั้นตอนปฏิบัติ (Step 1-2-3 + FAT/SAT test table)
   - Section 4: สรุปสิ่งที่แนะนำให้แก้ก่อน (`P1` แดง / `P2` ส้ม / `P3` เขียว)
   - Closing Callout: `### ขอเน้น 1 ประเด็น` + concrete next actions
   - If `generative_ui` is available, include a compact interactive widget (`<= 450px`) with Checklist / Step 1-N / P1-P2-P3 views.
"""


@mcp.prompt()
def recover_tags_from_wiring_pdf(wiring_pdf_path: str, project_path: str = "") -> str:
    """Guided workflow prompt for recovering missing PLC tag names from a wiring diagram PDF."""
    target_step = (
        f'Call `step7_list_programs(project="{project_path}")`.'
        if project_path
        else "Call `step7_attach_open_project()` to auto-attach to the project currently open in SIMATIC Manager."
    )
    return f"""Recover missing STEP 7 Classic PLC tag names using wiring diagram PDF `{wiring_pdf_path}`.

Follow this exact safety-first workflow:
1. {target_step}
2. Call `step7_list_blocks` and `step7_scan_used_addresses` (with `areas=["I","Q","IB","IW","ID","QB","QW","QD","PIB","PIW","PID","PQB","PQW","PQD"]`) to inventory every I/O address actually used in the backup PLC program. Keep note of the returned `awl_directory`.
3. Call `wiring_pdf_inspect(pdf_path="{wiring_pdf_path}")` to locate all PLC I/O module pages (SM321/SM322/SM331/DI/DO/AI/AO).
4. If the PDF has clean vector tables, call `wiring_pdf_extract_layout` or `wiring_pdf_extract_io_candidates`. If pages are scanned or visually complex, call `wiring_pdf_render_pages` and inspect the PNG images carefully to extract exact `(address, symbol, data_type, comment, device_tag, page_number)` entries.
5. Call `step7_preview_tag_rename` passing the extracted `candidates` and the `awl_directory` from Step 2.
6. Present the `markdown_summary` diff table (including any unmapped PLC I/O addresses or conflicts) to the user and ask for confirmation.
7. Only after the user approves, call `step7_apply_tag_renames(..., confirm_apply=True)` — which automatically backs up the original Symbol Table (.SDF) before importing into STEP 7 Classic.
8. Optional Phase 2: Re-read key `FC`/`FB`/`DB` blocks with `step7_read_block` (now with meaningful I/O tag names!) to infer logical names for unnamed `M` bits, `DB`s, and `FC`/`FB` blocks, and present a second dry-run proposal.
"""


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
