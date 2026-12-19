# step7-classic-mcp-hardened

MCP server for **Siemens STEP 7 Classic / SIMATIC Manager V5.x** (S7-300/400,
`.s7p` projects). It reads real projects through the STEP 7 COM interface,
exports and parses AWL/STL blocks, inventories used addresses, extracts I/O
candidates from wiring PDFs, and performs guarded writes (symbol table,
tag renames, AWL source import + compile) with content-bound confirmation
tokens and read-back verification.

This is **not** a TIA Portal server and it **never downloads to a PLC**.

Version: **0.2.0** · License: MIT · Based on the MIT-licensed
[MCP-STEP7-READER](https://github.com/kensfpon/MCP-STEP7-READER), extended
with backup, whole-program export, verified source import/compile, and
symbol-table import tools plus extensive failure-injection hardening.

## Requirements

- Windows with SIMATIC Manager V5.5 / V5.6 / V5.7 installed (32-bit COM:
  `Simatic.Simatic.1`). The COM bridge runs through 32-bit Windows PowerShell;
  the MCP server itself is 64-bit Python ≥ 3.11.
- Export/compile (`GenerateSource` / `Compile`) must run in the interactive
  desktop session; in SSH session 0 those COM calls can hang. Read-only
  calls also work over SSH.
- COM only sees **registered** projects. To work on a copy, register it in
  SIMATIC Manager first (or create a registered skeleton and replace its
  contents), then reference it by full path.

## Install

```powershell
git clone <this-repository>
cd step7-classic-mcp-hardened
uv sync
uv run step7-classic-mcp
```

Configure your MCP client to launch
`.venv\Scripts\step7-classic-mcp.exe` (stdio), or run
`uv run step7-mcp-setup` for guided client configuration.

For on-demand use without a resident process:

```powershell
python tools\run_once.py .venv\Scripts\step7-classic-mcp.exe calls.json
```

## Tools (19)

| Tool | Purpose |
|---|---|
| `step7_health_check` | 32-bit COM connectivity and registered-project count |
| `step7_attach_open_project` | Detect the project open in SIMATIC Manager |
| `step7_list_projects` | Registered projects |
| `step7_list_programs` | S7 programs in a project |
| `step7_list_blocks` | Blocks in a program |
| `step7_read_block` | Export + parse one block (interface, calls, addresses, raw AWL) |
| `step7_get_program_structure` | Call hierarchy |
| `step7_scan_used_addresses` | Inventory I/Q/PIW/PQW/M/DB/T/C addresses |
| `step7_get_symbol_table` | Read/search symbols |
| `step7_inspect_wiring_pdf` | PDF page/text quality and module detection |
| `step7_render_pdf_pages` | Render PDF pages to PNG |
| `step7_extract_pdf_text_layout` | Positioned PDF text |
| `step7_extract_pdf_io_candidates` | I/O tag candidates from wiring PDFs |
| `step7_preview_tag_rename` | Dry-run tag rename plan and conflicts |
| `step7_apply_tag_renames` | Apply tag renames (guarded, confirm token) |
| `step7_backup_project` | Timestamped project backup copy |
| `step7_export_program_source` | Export every block of a program to AWL |
| `step7_import_source_compile` | Import AWL source + compile, read-back verified (guarded) |
| `step7_import_symbol_table` | Import `.sdf` symbol table with backup (guarded) |

## Safety model for writes

- Every write tool defaults to a **precheck** (`confirm_apply=False`) that
  writes nothing and returns a `confirm_token` bound to the exact file
  content and target project/program. If the content changes after the
  precheck, the token is rejected.
- `step7_import_source_compile` never trusts the COM `Compile()` return
  value (it reports no error count). After compiling it re-exports the
  target block and sets `verified=true` only when the read-back source
  proves the new logic is in the block. Compile/save failures return
  `applied=false`, `verified=false`, the failing `stage`, and
  `partial_apply_possible` when the block may already have changed.
- Symbol-table import backs up the current table first. Chinese comments
  require GBK-encoded `.sdf` files; UTF-8 produces mojibake.
- Source names are sanitized to ASCII and truncated to ≤ 22 characters
  (long names keep a deterministic hash suffix), because STEP 7 silently
  fails to find longer source names.
- Always work on a **project copy**, keep a backup, and confirm the final
  error count with a full compile in the SIMATIC Manager GUI before any
  download. Downloading is your manual step; this server cannot do it.

## Known limitations

- **S7-GRAPH blocks cannot be compiled through COM.** GRAPH sources are
  rejected with a clear message; edit/compile them in the GUI (`.gr7`).
- COM `Compile()` returns no error/warning count. `verified` is based on
  read-back evidence; the GUI full-program compile remains authoritative.
- The first `GenerateSource`/`Compile` per block may throw an OLE error;
  the bridge retries automatically.
- Nonexistent project paths fail fast instead of being handed to COM
  `Projects.Item()`, which can hang or raise a modal dialog.
- Scan/export can skip an individual block whose `GenerateSource` fails;
  skipped blocks are reported explicitly, never silently dropped.
- Encrypted/know-how-protected blocks export without a parseable body and
  are reported with a warning.

## Development

```powershell
uv run --extra dev pytest -q
```

## License

MIT — see [LICENSE](./LICENSE). Original work: [kensfpon/MCP-STEP7-READER](https://github.com/kensfpon/MCP-STEP7-READER) (MIT); this hardened edition keeps the original copyright notice in LICENSE. STEP 7 and SIMATIC are trademarks of
Siemens; this project is not affiliated with Siemens.
