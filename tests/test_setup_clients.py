"""Tests for Codex, Claude Desktop, Claude Code, Antigravity, and Cursor MCP setup helpers."""

import asyncio
import json
import tomllib
from pathlib import Path

from step7_mcp.server import mcp
from step7_mcp.setup_clients import configure_client, upsert_codex_toml


def test_codex_toml_insert_and_update_preserves_other_sections(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        'model = "o3"\n\n'
        "[mcp_servers.other]\n"
        'command = "other.exe"\n'
        "args = []\n",
        encoding="utf-8",
    )

    res = configure_client(client="codex", config_path=cfg_path, dry_run=False)
    assert res["backup_path"].endswith(".bak")
    assert Path(res["backup_path"]).exists()

    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["model"] == "o3"
    assert parsed["mcp_servers"]["other"]["command"] == "other.exe"
    assert "step7-classic" in parsed["mcp_servers"]
    assert parsed["mcp_servers"]["step7-classic"]["tool_timeout_sec"] == 300

    # Idempotent update replaces existing block cleanly without duplicating header
    res2 = configure_client(client="codex", config_path=cfg_path, use_uv=True, dry_run=False)
    text2 = cfg_path.read_text(encoding="utf-8")
    assert text2.count("[mcp_servers.step7-classic]") == 1
    parsed2 = tomllib.loads(text2)
    assert parsed2["mcp_servers"]["step7-classic"]["command"] == "uv"
    assert parsed2["mcp_servers"]["other"]["command"] == "other.exe"


def test_claude_desktop_and_claude_code_json_merge(tmp_path: Path):
    desktop_cfg = tmp_path / "claude_desktop_config.json"
    desktop_cfg.write_text(json.dumps({"mcpServers": {"existing": {"command": "foo"}}}), encoding="utf-8")

    configure_client(client="claude-desktop", config_path=desktop_cfg, dry_run=False)
    data = json.loads(desktop_cfg.read_text(encoding="utf-8"))
    assert "existing" in data["mcpServers"]
    assert "step7-classic" in data["mcpServers"]
    assert "type" not in data["mcpServers"]["step7-classic"]

    code_cfg = tmp_path / ".claude.json"
    configure_client(client="claude-code", config_path=code_cfg, dry_run=False)
    code_data = json.loads(code_cfg.read_text(encoding="utf-8"))
    assert code_data["mcpServers"]["step7-classic"]["type"] == "stdio"


def test_codex_toml_upsert_empty():
    out = upsert_codex_toml("", "step7-classic", '[mcp_servers.step7-classic]\ncommand = "x"\n')
    parsed = tomllib.loads(out)
    assert parsed["mcp_servers"]["step7-classic"]["command"] == "x"


def test_mcp_tool_schemas_have_typed_candidate_properties():
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert len(by_name) == 19

    for tool_name in ("step7_preview_tag_rename", "step7_apply_tag_renames"):
        tool = by_name[tool_name]
        schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
        schema_str = json.dumps(schema)
        assert "PdfIoCandidate" in schema_str
        assert '"address"' in schema_str
        assert '"symbol"' in schema_str
        assert '"page_number"' in schema_str


def test_guided_coach_instructions_and_prompt_registered():
    prompts = asyncio.run(mcp.list_prompts())
    prompt_names = {p.name for p in prompts}
    assert "step7_guided_coach_review" in prompt_names
    assert "recover_tags_from_wiring_pdf" in prompt_names
    assert "confirm_token" in (mcp.instructions or "")
    assert "never downloads to a PLC" in (mcp.instructions or "")

