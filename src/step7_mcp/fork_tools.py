"""Fork additions (2026-12-12, Muse/yang hybrid route step 2).

Pure-logic helpers for the fork write/compile tools. Kept free of COM and
filesystem side effects (except reading readback files handed in as text) so
they can be unit-tested anywhere.

Key lesson baked in here: STEP 7 COM ``Compile()`` returning OK does NOT
prove compilation succeeded and returns no error count. ``verified`` is
therefore decided only from readback evidence (GenerateSource export after
compile), never from the Compile() return value.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

# STEP 7 source-object names are truncated at ~24 chars (field-verified
# 2026-12-14: a 25-char name imported via AddManySources could not be found
# afterwards and never compiled). Keep names <=22 chars for margin.
MAX_SOURCE_NAME_LEN = 22


def safe_source_name(raw: str) -> str:
    """Sanitize a source name and truncate it to MAX_SOURCE_NAME_LEN.

    Long names keep a recognizable prefix plus a short deterministic hash
    suffix, so two different long names sharing a prefix do not collide.
    """
    name = "".join(c if (c.isascii() and c.isalnum()) or c in "_-" else "_" for c in (raw or "").strip())
    name = name.strip("_-") or "imported_source"
    if len(name) <= MAX_SOURCE_NAME_LEN:
        return name
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
    prefix = name[: MAX_SOURCE_NAME_LEN - 7].rstrip("_-")
    return f"{prefix}_{digest}"

_BLOCK_DECL_RE = re.compile(
    r"^\s*(FUNCTION_BLOCK|FUNCTION|ORGANIZATION_BLOCK|DATA_BLOCK|TYPE)\s+"
    r"(?:\"([^\"]+)\"|([A-Za-z_][\w]*\s*\d*|FB\s*\d+|FC\s*\d+|OB\s*\d+|DB\s*\d+|UDT\s*\d+))",
    re.IGNORECASE | re.MULTILINE,
)
_TITLE_RE = re.compile(r"^[ \t]*TITLE[ \t]*=[ \t]*(.*?)[ \t]*$", re.IGNORECASE | re.MULTILINE)
_GRAPH_RE = re.compile(
    r"(^\s*GRAPH\b|LANGUAGE\s*[:=]\s*GRAPH|S7-GRAPH|GRAPH\s+SEQUENCER)",
    re.IGNORECASE | re.MULTILINE,
)

_KIND_PREFIX = {
    "FUNCTION_BLOCK": "FB",
    "FUNCTION": "FC",
    "ORGANIZATION_BLOCK": "OB",
    "DATA_BLOCK": "DB",
    "TYPE": "UDT",
}


def normalize_block_name(raw: str) -> str:
    """'FB 10' / 'fb10' -> 'FB10'; symbolic names kept as-is (stripped)."""
    name = re.sub(r"\s+", "", raw.strip().strip('"'))
    m = re.fullmatch(r"(FB|FC|OB|DB|UDT|SFB|SFC)(\d+)", name, re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()}{int(m.group(2))}"
    return raw.strip().strip('"')


def _strip_comments(text: str) -> str:
    text = re.sub(r"\(\*.*?\*\)", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def parse_source_blocks(text: str) -> list[dict[str, Any]]:
    """Parse block declarations + TITLE texts from an AWL/STL source text."""
    text = _strip_comments(text)
    decls = list(_BLOCK_DECL_RE.finditer(text))
    blocks: list[dict[str, Any]] = []
    for i, m in enumerate(decls):
        kind = m.group(1).upper()
        raw_name = m.group(2) or m.group(3) or ""
        start = m.start()
        end = decls[i + 1].start() if i + 1 < len(decls) else len(text)
        segment = text[start:end]
        titles = [t.strip() for t in _TITLE_RE.findall(segment) if t.strip()]
        blocks.append(
            {
                "kind": kind,
                "block_type": _KIND_PREFIX.get(kind, ""),
                "name": normalize_block_name(raw_name),
                "raw_name": raw_name.strip(),
                "title_texts": titles,
                "title_nonempty_lines": len(titles),
            }
        )
    return blocks


def detect_graph_source(text: str, filename: str = "") -> bool:
    """True if the source looks like S7-GRAPH (COM cannot compile GRAPH)."""
    if filename.lower().endswith(".gr7"):
        return True
    return bool(_GRAPH_RE.search(_strip_comments(text)))


def count_title_lines(text: str) -> int:
    return sum(1 for t in _TITLE_RE.findall(text) if t.strip())


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def verify_compiled_blocks(
    expected: list[dict[str, Any]],
    readbacks: dict[str, str | None],
    before: dict[str, dict[str, Any]] | None = None,
    after: dict[str, dict[str, Any]] | None = None,
    before_texts: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Decide verified purely from readback evidence.

    Per expected block, verified requires ALL of:
      - readback export exists and is non-empty
      - readback contains a declaration of the same block
      - every non-empty TITLE text from the source appears in the readback
        (catches the classic false-success: compile failed, old block with
        old TITLE is still there)
      - if before/after block metadata is given and the block existed
        before, its Modified stamp or Size must have changed, UNLESS a
        source TITLE text was not present before (new marker compiled in).
        When no TITLE texts exist in the source, the metadata change is
        the only evidence and is required.
    """
    before = before or {}
    after = after or {}
    results: list[dict[str, Any]] = []
    for exp in expected:
        name = exp["name"]
        text = readbacks.get(name)
        reasons: list[str] = []
        if not text or not text.strip():
            reasons.append("readback export missing or empty")
            results.append(
                {"name": name, "verified": False, "reasons": reasons,
                 "readback_title_nonempty_lines": 0}
            )
            continue
        decl_names = [b["name"] for b in parse_source_blocks(text)]
        if name not in decl_names:
            reasons.append(f"readback does not declare {name} (found {decl_names})")
        rb_titles = {_norm_ws(t) for t in _TITLE_RE.findall(text)}
        missing_titles = [t for t in exp.get("title_texts", []) if _norm_ws(t) not in rb_titles]
        if missing_titles:
            reasons.append(f"source TITLE text not in readback: {missing_titles}")
        b_meta, a_meta = before.get(name), after.get(name)
        if b_meta and a_meta:
            changed = (
                str(b_meta.get("modified", "")) != str(a_meta.get("modified", ""))
                or b_meta.get("size") != a_meta.get("size")
            )
            bt = (before_texts or {}).get(name)
            content_changed = bt is not None and _norm_ws(bt) != _norm_ws(text)
            if not changed and not content_changed:
                reasons.append(
                    "block Modified/Size and readback content unchanged vs before; "
                    "cannot prove the new source was compiled in"
                )
        results.append(
            {
                "name": name,
                "verified": not reasons,
                "reasons": reasons,
                "readback_title_nonempty_lines": count_title_lines(text),
                "readback_bytes": len(text.encode("utf-8", "replace")),
            }
        )
    return {
        "verified": bool(results) and all(r["verified"] for r in results),
        "blocks": results,
    }
