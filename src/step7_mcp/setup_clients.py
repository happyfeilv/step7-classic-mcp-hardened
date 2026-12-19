"""CLI helper to configure step7-classic-mcp for Codex, Claude Desktop, Claude Code, Antigravity, and Cursor."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

SUPPORTED_CLIENTS = ("codex", "claude-desktop", "claude-code", "antigravity", "cursor")


def detect_server_command(use_uv: bool = False, repo_root: Path | None = None) -> tuple[str, list[str]]:
    """Resolve the command and args to launch step7-classic-mcp reliably."""
    root = repo_root or Path(__file__).resolve().parents[2]
    if use_uv:
        return ("uv", ["--directory", str(root), "run", "step7-classic-mcp"])

    exe_candidates = [
        root / ".venv" / "Scripts" / "step7-classic-mcp.exe",
        Path(sys.executable).with_name("step7-classic-mcp.exe"),
        Path(sys.executable).with_name("step7-classic-mcp"),
    ]
    for cand in exe_candidates:
        if cand.exists():
            return (str(cand), [])

    return (sys.executable, ["-m", "step7_mcp.server"])


def get_client_config_path(client: str, home_dir: Path | None = None, appdata_dir: Path | None = None) -> Path:
    """Return the standard config file path for a given MCP client."""
    home = home_dir or Path.home()
    appdata = appdata_dir or Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))

    if client == "codex":
        return home / ".codex" / "config.toml"
    if client == "claude-desktop":
        return appdata / "Claude" / "claude_desktop_config.json"
    if client == "claude-code":
        return home / ".claude.json"
    if client == "antigravity":
        return home / ".gemini" / "config" / "mcp_config.json"
    if client == "cursor":
        return home / ".cursor" / "mcp.json"
    raise ValueError(f"Unsupported client: {client}. Choose from: {', '.join(SUPPORTED_CLIENTS)}")


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_codex_toml_block(
    server_name: str,
    command: str,
    args: list[str],
    startup_timeout_sec: int = 30,
    tool_timeout_sec: int = 300,
) -> str:
    """Render a [mcp_servers.<name>] TOML block compatible with OpenAI Codex."""
    args_toml = ", ".join(_toml_quote(a) for a in args)
    # Forward slashes in TOML avoid Windows escaping edge cases and work natively on Windows
    cmd_clean = command.replace("\\", "/") if os.name == "nt" else command
    return (
        f"[mcp_servers.{server_name}]\n"
        f"command = {_toml_quote(cmd_clean)}\n"
        f"args = [{args_toml}]\n"
        f"startup_timeout_sec = {startup_timeout_sec}\n"
        f"tool_timeout_sec = {tool_timeout_sec}\n"
    )


def upsert_codex_toml(existing_text: str, server_name: str, block_text: str) -> str:
    """Insert or replace [mcp_servers.<server_name>] in a Codex config.toml without touching other sections."""
    header_pattern = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(server_name)}\]\s*\r?\n.*?(?=^\[|\Z)"
    )
    if header_pattern.search(existing_text):
        replacement = block_text.rstrip() + "\n\n"
        updated = header_pattern.sub(lambda _m: replacement, existing_text, count=1)
        return updated.rstrip() + "\n"

    base = existing_text.rstrip()
    if not base:
        return block_text
    return base + "\n\n" + block_text


def upsert_json_mcp_config(
    existing_data: dict[str, Any],
    server_name: str,
    command: str,
    args: list[str],
    include_type_stdio: bool = False,
) -> dict[str, Any]:
    """Insert or update mcpServers[server_name] in JSON-based MCP client configs."""
    data = dict(existing_data)
    servers = dict(data.get("mcpServers") or {})
    entry: dict[str, Any] = {
        "command": command,
        "args": list(args),
    }
    if include_type_stdio:
        entry = {"type": "stdio", **entry}
    servers[server_name] = entry
    data["mcpServers"] = servers
    return data


def configure_client(
    client: str,
    server_name: str = "step7-classic",
    use_uv: bool = False,
    dry_run: bool = False,
    config_path: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Configure a single MCP client safely (creates a .bak backup before writing)."""
    target_path = config_path or get_client_config_path(client)
    command, args = detect_server_command(use_uv=use_uv, repo_root=repo_root)

    if client == "codex":
        existing = target_path.read_text(encoding="utf-8") if target_path.exists() else ""
        block = render_codex_toml_block(server_name=server_name, command=command, args=args)
        new_content = upsert_codex_toml(existing, server_name=server_name, block_text=block)
    else:
        existing_data: dict[str, Any] = {}
        if target_path.exists():
            raw = target_path.read_text(encoding="utf-8").strip()
            if raw:
                existing_data = json.loads(raw)
        updated_data = upsert_json_mcp_config(
            existing_data=existing_data,
            server_name=server_name,
            command=command,
            args=args,
            include_type_stdio=(client == "claude-code"),
        )
        new_content = json.dumps(updated_data, indent=2, ensure_ascii=False) + "\n"

    backup_path = ""
    if not dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        if target_path.exists():
            bak = target_path.with_suffix(target_path.suffix + ".bak")
            shutil.copy2(target_path, bak)
            backup_path = str(bak)
        target_path.write_text(new_content, encoding="utf-8")

    return {
        "client": client,
        "config_path": str(target_path),
        "backup_path": backup_path,
        "command": command,
        "args": args,
        "dry_run": dry_run,
        "content_preview": new_content if dry_run else "",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="step7-mcp-setup",
        description="Configure step7-classic-mcp for OpenAI Codex, Claude Desktop, Claude Code, Antigravity, or Cursor.",
    )
    parser.add_argument(
        "--client",
        required=True,
        choices=[*SUPPORTED_CLIENTS, "all"],
        help="Target MCP client to configure (or 'all').",
    )
    parser.add_argument(
        "--server-name",
        default="step7-classic",
        help="MCP server identifier (default: step7-classic).",
    )
    parser.add_argument(
        "--use-uv",
        action="store_true",
        help="Use 'uv --directory ... run step7-classic-mcp' instead of direct .venv executable.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resulting configuration without writing to disk.",
    )
    args = parser.parse_args(argv)

    targets = list(SUPPORTED_CLIENTS) if args.client == "all" else [args.client]
    for client in targets:
        res = configure_client(
            client=client,
            server_name=args.server_name,
            use_uv=args.use_uv,
            dry_run=args.dry_run,
        )
        status = "[DRY-RUN]" if args.dry_run else "[UPDATED]"
        print(f"{status} {client} -> {res['config_path']}")
        if res["backup_path"]:
            print(f"  Backup saved: {res['backup_path']}")
        if args.dry_run:
            print(res["content_preview"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
