"""Fork tools pure-logic tests (2026-12-12)."""
from step7_mcp.fork_tools import (
    MAX_SOURCE_NAME_LEN,
    count_title_lines,
    detect_graph_source,
    normalize_block_name,
    parse_source_blocks,
    safe_source_name,
    verify_compiled_blocks,
)

FC_SRC = """FUNCTION FC1 : VOID
TITLE =FORK_MARKER_1
// comment
BEGIN
NETWORK
TITLE =network one
      SET;
      SAVE;
END_FUNCTION
"""

FB_SRC = """FUNCTION_BLOCK FB 10
TITLE =
VAR_INPUT
  x : BOOL;
END_VAR
BEGIN
END_FUNCTION_BLOCK

DATA_BLOCK DB10
TITLE =data title
BEGIN
END_DATA_BLOCK

TYPE UDT1
  STRUCT
    a : BOOL;
  END_STRUCT;
END_TYPE
"""


def test_normalize():
    assert normalize_block_name("FB 10") == "FB10"
    assert normalize_block_name("fc1") == "FC1"
    assert normalize_block_name('"My Block"') == "My Block"


def test_parse_blocks_and_titles():
    blocks = parse_source_blocks(FC_SRC)
    assert [b["name"] for b in blocks] == ["FC1"]
    assert blocks[0]["block_type"] == "FC"
    assert blocks[0]["title_texts"] == ["FORK_MARKER_1", "network one"]

    blocks = parse_source_blocks(FB_SRC)
    assert [b["name"] for b in blocks] == ["FB10", "DB10", "UDT1"]
    assert blocks[0]["title_texts"] == []
    assert blocks[1]["title_texts"] == ["data title"]


def test_graph_detection():
    assert detect_graph_source("FUNCTION_BLOCK FB1\nGRAPH\n", "x.awl")
    assert detect_graph_source("anything", "seq.gr7")
    assert not detect_graph_source(FC_SRC, "fc1.awl")


def test_count_title_lines():
    assert count_title_lines(FC_SRC) == 2
    assert count_title_lines("TITLE =\nTITLE =  \n") == 0


def test_verify_success_by_readback_marker():
    expected = parse_source_blocks(FC_SRC)
    readback = FC_SRC.replace("SET;", "SET;  // exported")
    res = verify_compiled_blocks(expected, {"FC1": readback})
    assert res["verified"] is True


def test_verify_false_success_old_block_remains():
    # Compile failed silently: old block (old TITLE) still exported.
    expected = parse_source_blocks(FC_SRC)
    old = FC_SRC.replace("FORK_MARKER_1", "old title")
    res = verify_compiled_blocks(expected, {"FC1": old})
    assert res["verified"] is False
    assert "TITLE" in res["blocks"][0]["reasons"][0]


def test_verify_missing_readback():
    expected = parse_source_blocks(FC_SRC)
    res = verify_compiled_blocks(expected, {"FC1": None})
    assert res["verified"] is False


def test_verify_no_title_needs_metadata_change():
    src = "FUNCTION FC2 : VOID\nTITLE =\nBEGIN\nEND_FUNCTION\n"
    expected = parse_source_blocks(src)
    same = {"FC2": {"modified": "2026-01-01", "size": 100}}
    res = verify_compiled_blocks(expected, {"FC2": src}, before=same, after=dict(same))
    assert res["verified"] is False
    changed = {"FC2": {"modified": "2026-01-02", "size": 100}}
    res = verify_compiled_blocks(expected, {"FC2": src}, before=same, after=changed)
    assert res["verified"] is True


def test_safe_source_name_short_unchanged():
    assert safe_source_name("FC1") == "FC1"
    assert safe_source_name("FC1_recheck_20261214") == "FC1_recheck_20261214"  # 20 chars
    assert safe_source_name("") == "imported_source"
    assert safe_source_name("a b.c") == "a_b_c"


def test_safe_source_name_long_truncated():
    # 25-char name that failed in the field (2026-12-14 recheck)
    name = safe_source_name("FC1_recheck_20261214_1200")
    assert len(name) <= MAX_SOURCE_NAME_LEN
    assert name.startswith("FC1_recheck_")
    # deterministic
    assert name == safe_source_name("FC1_recheck_20261214_1200")
    # different long names sharing a prefix do not collide
    other = safe_source_name("FC1_recheck_20261214_1300")
    assert other != name
    assert len(safe_source_name("X" * 100)) <= MAX_SOURCE_NAME_LEN


def test_safe_source_name_prefix_siblings_stay_distinct():
    # Failure-injection regression (2026-12-19): a decoy source whose name
    # has the target name as a prefix must never collapse onto the target.
    assert safe_source_name("FC1_prefix_decoy") != safe_source_name("FC1_prefix_decoy2")
    long_a = safe_source_name("FC1_prefix_long_shared_aaaaaaaaaaaaaaaaaaaa_decoy")
    long_b = safe_source_name("FC1_prefix_long_shared_bbbbbbbbbbbbbbbbbbbb_target")
    assert long_a != long_b
    assert len(long_a) <= MAX_SOURCE_NAME_LEN
    assert len(long_b) <= MAX_SOURCE_NAME_LEN
