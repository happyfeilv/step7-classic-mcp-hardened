"""Cross-check and safe tag renaming engine for Siemens STEP 7 Classic."""

from __future__ import annotations

from typing import Iterable

from .models import (
    PdfIoCandidate,
    RenameAction,
    RenameDiffReport,
    SymbolEntry,
    UsedAddressInfo,
)
from .sdf_parser import (
    MAX_COMMENT_LENGTH,
    MAX_SYMBOL_LENGTH,
    infer_data_type,
    is_valid_step7_address,
    normalize_address,
    sanitize_symbol_name,
    validate_symbol_entry,
)


def build_rename_plan(
    candidates: Iterable[PdfIoCandidate],
    existing_symbols: Iterable[SymbolEntry] = (),
    used_addresses: Iterable[UsedAddressInfo] = (),
    include_page_ref_in_comment: bool = True,
    auto_sanitize: bool = True,
    auto_resolve_collisions: bool = True,
    preserve_unmatched_existing: bool = True,
) -> tuple[RenameDiffReport, list[SymbolEntry]]:
    """Build a validated dry-run diff and merged Symbol Table from PDF wiring candidates.

    Safety guarantees:
      - Normalizes German/IEC addresses (e.g. 'E0.0' -> 'I 0.0', 'A4.1' -> 'Q 4.1')
      - Enforces STEP 7 Classic 24-char symbol limit & 80-char comment limit
      - Detects symbol-name collisions across different addresses
      - Cross-references candidates against actual addresses used in PLC OB/FB/FC/DB blocks
      - Preserves all untouched existing symbols (e.g. OB/FB/FC/DB/M symbols) by default
    """
    existing_by_addr: dict[str, SymbolEntry] = {}
    existing_by_sym_upper: dict[str, str] = {}
    for sym in existing_symbols:
        norm_addr = normalize_address(sym.address)
        entry = SymbolEntry(
            symbol=sym.symbol.strip(),
            address=norm_addr,
            data_type=sym.data_type.strip() or infer_data_type(norm_addr),
            comment=sym.comment.strip(),
        )
        existing_by_addr[norm_addr] = entry
        if entry.symbol:
            existing_by_sym_upper[entry.symbol.upper()] = norm_addr

    used_by_addr: dict[str, UsedAddressInfo] = {
        normalize_address(u.address): u for u in used_addresses
    }

    actions: list[RenameAction] = []
    report_warnings: list[str] = []

    # Track merged table (start from existing if preserving)
    merged_by_addr: dict[str, SymbolEntry] = dict(existing_by_addr) if preserve_unmatched_existing else {}
    # Reserve names already used by addresses NOT being modified, plus newly assigned names
    candidate_list = list(candidates)
    candidate_addrs = {normalize_address(c.address) for c in candidate_list if c.address.strip()}

    claimed_names: dict[str, str] = {}
    for addr, sym in merged_by_addr.items():
        if addr not in candidate_addrs and sym.symbol:
            claimed_names[sym.symbol.upper()] = addr

    seen_cand_addrs: set[str] = set()
    create_count = rename_count = update_comment_count = unchanged_count = conflict_count = 0
    matched_used_plc = 0
    spare_pdf_not_in_plc: list[str] = []

    for cand in candidate_list:
        norm_addr = normalize_address(cand.address)
        item_warnings: list[str] = []

        if not norm_addr or not is_valid_step7_address(norm_addr):
            conflict_count += 1
            actions.append(
                RenameAction(
                    address=cand.address,
                    new_symbol=cand.symbol,
                    data_type=cand.data_type or "UNKNOWN",
                    new_comment=cand.comment,
                    status="conflict",
                    warnings=[f"Invalid STEP 7 operand address: '{cand.address}'."],
                )
            )
            continue

        if norm_addr in seen_cand_addrs:
            conflict_count += 1
            actions.append(RenameAction(address=cand.address, new_symbol=cand.symbol,
                data_type=cand.data_type or "UNKNOWN", new_comment=cand.comment, status="conflict",
                warnings=[f"Duplicate candidate for address '{norm_addr}'."]))
            continue
        seen_cand_addrs.add(norm_addr)

        raw_sym = cand.symbol.strip()
        new_sym = sanitize_symbol_name(raw_sym, MAX_SYMBOL_LENGTH) if auto_sanitize else raw_sym
        if new_sym != raw_sym:
            item_warnings.append(f"Sanitized symbol '{raw_sym}' -> '{new_sym}'.")

        # Build comment with optional PDF page reference and device tag
        comment_parts: list[str] = []
        if include_page_ref_in_comment and cand.page_number is not None:
            comment_parts.append(f"[P.{cand.page_number}]")
        if cand.device_tag and cand.device_tag.strip() and cand.device_tag.strip() not in cand.comment:
            comment_parts.append(cand.device_tag.strip())
        if cand.comment.strip():
            comment_parts.append(cand.comment.strip())
        new_comment = " ".join(comment_parts).strip()
        if len(new_comment) > MAX_COMMENT_LENGTH:
            new_comment = new_comment[:MAX_COMMENT_LENGTH].rstrip()
            item_warnings.append(f"Truncated comment to {MAX_COMMENT_LENGTH} chars.")

        old_entry = existing_by_addr.get(norm_addr)
        old_sym = old_entry.symbol if old_entry else ""
        old_comment = old_entry.comment if old_entry else ""
        data_type = (
            cand.data_type.strip().upper()
            if cand.data_type.strip()
            else (old_entry.data_type if old_entry else infer_data_type(norm_addr))
        )

        # Check name collision against another address
        conflict_addr = claimed_names.get(new_sym.upper())
        has_conflict = False
        if conflict_addr is not None and conflict_addr != norm_addr:
            if auto_resolve_collisions:
                resolved = _make_unique_symbol(new_sym, claimed_names)
                item_warnings.append(
                    f"Symbol '{new_sym}' collided with address '{conflict_addr}'; renamed to '{resolved}'."
                )
                new_sym = resolved
            else:
                has_conflict = True
                item_warnings.append(
                    f"Symbol '{new_sym}' already assigned to address '{conflict_addr}'."
                )

        proposed_entry = SymbolEntry(
            symbol=new_sym,
            address=norm_addr,
            data_type=data_type,
            comment=new_comment,
        )
        validation_issues = validate_symbol_entry(proposed_entry)
        if validation_issues:
            item_warnings.extend(validation_issues)
            if validation_issues:
                has_conflict = True

        used_info = used_by_addr.get(norm_addr)
        is_used = used_info is not None
        used_blocks = list(used_info.used_in_blocks) if used_info else []
        if used_by_addr:
            if is_used:
                matched_used_plc += 1
            else:
                spare_pdf_not_in_plc.append(norm_addr)

        if has_conflict:
            conflict_count += 1
            status = "conflict"
        else:
            claimed_names[new_sym.upper()] = norm_addr
            merged_by_addr[norm_addr] = proposed_entry
            if not old_entry or not old_sym:
                create_count += 1
                status = "create"
            elif old_sym != new_sym:
                rename_count += 1
                status = "rename"
            elif old_comment != new_comment:
                update_comment_count += 1
                status = "update_comment"
            else:
                unchanged_count += 1
                status = "unchanged"

        actions.append(
            RenameAction(
                address=norm_addr,
                old_symbol=old_sym,
                new_symbol=new_sym,
                data_type=data_type,
                old_comment=old_comment,
                new_comment=new_comment,
                status=status,
                used_in_plc=is_used,
                used_in_blocks=used_blocks,
                warnings=item_warnings,
            )
        )

    # Identify PLC I/O addresses used in code that still have NO symbol after merging
    io_areas = {"I", "IB", "IW", "ID", "PIB", "PIW", "PID", "Q", "QB", "QW", "QD", "PQB", "PQW", "PQD"}
    unmapped_used_plc = [
        addr
        for addr, info in used_by_addr.items()
        if info.area in io_areas and (addr not in merged_by_addr or not merged_by_addr[addr].symbol)
    ]

    report = RenameDiffReport(
        total_candidates=len(actions),
        create_count=create_count,
        rename_count=rename_count,
        update_comment_count=update_comment_count,
        unchanged_count=unchanged_count,
        conflict_count=conflict_count,
        matched_used_plc_addresses=matched_used_plc,
        unmapped_used_plc_addresses=sorted(unmapped_used_plc),
        spare_pdf_addresses_not_in_plc=sorted(spare_pdf_not_in_plc),
        actions=actions,
        warnings=report_warnings,
    )

    merged_entries = sorted(merged_by_addr.values(), key=lambda e: (e.address, e.symbol))
    return report, merged_entries


def _make_unique_symbol(base: str, claimed_names: dict[str, str]) -> str:
    for idx in range(1, 100):
        suffix = f"_{idx}"
        trimmed = base[: MAX_SYMBOL_LENGTH - len(suffix)].rstrip("_")
        candidate = f"{trimmed}{suffix}"
        if candidate.upper() not in claimed_names:
            return candidate
    return base[:MAX_SYMBOL_LENGTH]


def format_diff_markdown(report: RenameDiffReport) -> str:
    """Format a RenameDiffReport as a readable Markdown table for engineering review."""
    lines = [
        "### STEP 7 Tag Rename Dry-Run Summary",
        "",
        f"- **Total Candidates:** {report.total_candidates}",
        f"- **Create (New Tag):** {report.create_count} | **Rename:** {report.rename_count} | "
        f"**Update Comment:** {report.update_comment_count} | **Unchanged:** {report.unchanged_count} | "
        f"**Conflicts:** {report.conflict_count}",
    ]
    if report.matched_used_plc_addresses or report.unmapped_used_plc_addresses:
        lines.append(
            f"- **PLC Cross-Check:** {report.matched_used_plc_addresses} matched used PLC addresses | "
            f"{len(report.unmapped_used_plc_addresses)} used PLC I/O addresses still unmapped | "
            f"{len(report.spare_pdf_addresses_not_in_plc)} PDF addresses not found in scanned blocks"
        )
    lines.append("")
    lines.append("| Status | Address | Old Symbol | New Symbol | Type | Used in PLC | Comment | Warnings |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for act in report.actions:
        used_str = ", ".join(act.used_in_blocks[:4]) if act.used_in_blocks else ("Yes" if act.used_in_plc else "-")
        warn_str = "; ".join(act.warnings) if act.warnings else ""
        lines.append(
            f"| `{act.status}` | `{act.address}` | `{act.old_symbol or '-'}` | `{act.new_symbol}` | "
            f"`{act.data_type}` | {used_str} | {act.new_comment} | {warn_str} |"
        )

    if report.unmapped_used_plc_addresses:
        lines.append("")
        lines.append(
            "**Used PLC I/O addresses still unmapped:** "
            + ", ".join(f"`{a}`" for a in report.unmapped_used_plc_addresses[:50])
        )
    return "\n".join(lines)
