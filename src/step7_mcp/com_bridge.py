"""STEP 7 Classic COM Bridge.

On 64-bit Windows Python (the standard Python runtime), Siemens STEP 7 Classic's
`Simatic.Simatic.1` COM server (`S7ABATCX.DLL`) is a 32-bit InprocServer32 DLL.
This bridge automatically invokes a 32-bit PowerShell COM worker
(`SysWOW64\\WindowsPowerShell\\v1.0\\powershell.exe`) with UTF-8 JSON file IPC so
64-bit FastMCP + PyMuPDF works seamlessly with 32-bit STEP 7 Classic COM.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .fork_tools import safe_source_name
from .models import BlockInfo, ProgramInfo, ProjectInfo, SymbolEntry
from .sdf_parser import read_symbol_file, write_sdf_file

# STEP 7 Classic COM flags (verified from S7ABATCX.DLL TypeLib)
S7_GSF_INCLUDE_USED_BLOCKS = 16
S7_GSF_ABSOLUTE_SOURCE = 32
S7_GSF_GENERATE_SORTED = 64
S7_GSF_DO_OVERWRITE = 128
S7_GSF_HEADERS_ONLY = 256

S7_SYM_IMPORT_INSERT = 0
S7_SYM_IMPORT_OVERWRITE_NAME = 1
S7_SYM_IMPORT_OVERWRITE_OPERAND = 2

S7_ADDR_PRIORITY_ABSOLUTE = 2
S7_ADDR_PRIORITY_SYMBOLIC = 3

SYSWOW64_POWERSHELL = Path(r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe")
WORKER_SCRIPT = Path(__file__).with_name("s7_worker.ps1")


class Step7ComError(RuntimeError):
    """Raised when a STEP 7 Classic COM operation fails."""


class Step7ComBridge:
    """Bridge to Siemens STEP 7 Classic (SIMATIC Manager v5.x) via 32-bit COM."""

    def __init__(
        self,
        powershell_x86: Path | None = None,
        worker_script: Path | None = None,
        timeout_seconds: int = 120,
        work_dir: Path | None = None,
    ) -> None:
        self.powershell_x86 = powershell_x86 or SYSWOW64_POWERSHELL
        self.worker_script = worker_script or WORKER_SCRIPT
        self.timeout_seconds = timeout_seconds
        self.work_dir = work_dir or (Path(tempfile.gettempdir()) / "step7_classic_mcp")
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def _invoke(self, payload: dict[str, Any], timeout: int | None = None) -> dict[str, Any]:
        if os.name != "nt":
            raise Step7ComError("STEP 7 Classic COM bridge requires Windows with STEP 7 Classic installed.")
        if not self.powershell_x86.exists():
            raise Step7ComError(f"32-bit Windows PowerShell not found at: {self.powershell_x86}")
        if not self.worker_script.exists():
            raise Step7ComError(f"COM worker script not found at: {self.worker_script}")
        # Fail fast on a nonexistent project path: handing it to COM
        # Projects.Item() can hang / raise a modal dialog (2026-12-19).
        _proj = str(payload.get("project") or "")
        if _proj and ("\\" in _proj or "/" in _proj) and not Path(_proj).exists():
            raise Step7ComError(
                f"STEP 7 project path does not exist or is not registered: {_proj}"
            )

        with tempfile.TemporaryDirectory(prefix="s7ipc_", dir=str(self.work_dir)) as tmp:
            tmp_path = Path(tmp)
            req_file = tmp_path / "request.json"
            res_file = tmp_path / "response.json"
            req_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            cmd = [
                str(self.powershell_x86),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.worker_script),
                "-RequestFile",
                str(req_file),
                "-ResponseFile",
                str(res_file),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout or self.timeout_seconds,
                    encoding="utf-8",
                    errors="replace",
                )
            except subprocess.TimeoutExpired as exc:
                raise Step7ComError(
                    f"STEP 7 COM action '{payload.get('action')}' timed out after {timeout or self.timeout_seconds}s."
                ) from exc

            if res_file.exists():
                resp = json.loads(res_file.read_text(encoding="utf-8"))
                if not resp.get("ok"):
                    raise Step7ComError(resp.get("error") or resp.get("detail") or "Unknown STEP 7 COM error.")
                return resp.get("data", {})

            stderr = (proc.stderr or "").strip()
            stdout = (proc.stdout or "").strip()
            raise Step7ComError(
                f"STEP 7 COM worker exited with code {proc.returncode} without response. "
                f"stderr={stderr!r} stdout={stdout!r}"
            )

    def ping(self) -> dict[str, Any]:
        """Verify 32-bit COM connectivity to Simatic.Simatic.1."""
        return self._invoke({"action": "ping"}, timeout=30)

    def list_projects(self) -> list[ProjectInfo]:
        """List projects registered in SIMATIC Manager."""
        data = self._invoke({"action": "list_projects"})
        return [ProjectInfo(**item) for item in data.get("projects", [])]

    def list_programs(self, project: str) -> tuple[str, str, list[ProgramInfo]]:
        """List S7 programs inside a STEP 7 project (by name or .s7p path)."""
        data = self._invoke({"action": "list_programs", "project": project})
        programs = [ProgramInfo(**item) for item in data.get("programs", [])]
        return data.get("project_name", ""), data.get("project_path", ""), programs

    def list_blocks(
        self,
        project: str,
        program: str = "",
        block_types: list[str] | None = None,
    ) -> list[BlockInfo]:
        """List blocks (OB, FB, FC, DB, UDT, etc.) in an S7 program."""
        data = self._invoke(
            {
                "action": "list_blocks",
                "project": project,
                "program": program,
                "block_types": block_types or [],
            }
        )
        return [BlockInfo(**item) for item in data.get("blocks", [])]

    def export_block_source(
        self,
        project: str,
        block_name: str,
        program: str = "",
        output_file: str | Path | None = None,
        absolute_addresses: bool = False,
    ) -> Path:
        """Export a single PLC block (OB/FB/FC/DB/UDT) to an .AWL source file."""
        if output_file is None:
            safe = "".join(c if c.isalnum() or c == "_" else "_" for c in block_name)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            out_path = self.work_dir / "exports" / f"{safe}_{ts}.awl"
        else:
            out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        flags = S7_GSF_DO_OVERWRITE | (S7_GSF_ABSOLUTE_SOURCE if absolute_addresses else 0)
        self._invoke(
            {
                "action": "export_block_source",
                "project": project,
                "program": program,
                "block_name": block_name,
                "output_file": str(out_path),
                "flags": flags,
            }
        )
        return out_path

    def export_all_blocks_source(
        self,
        project: str,
        program: str = "",
        output_dir: str | Path | None = None,
        block_types: list[str] | None = None,
        absolute_addresses: bool = False,
    ) -> dict[str, Any]:
        """Export all user blocks (OB/FB/FC/DB/UDT) to individual .AWL files."""
        if output_dir is None:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            out_path = self.work_dir / "exports" / f"all_blocks_{ts}"
        else:
            out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)

        flags = S7_GSF_DO_OVERWRITE | (S7_GSF_ABSOLUTE_SOURCE if absolute_addresses else 0)
        return self._invoke(
            {
                "action": "export_all_blocks_source",
                "project": project,
                "program": program,
                "output_dir": str(out_path),
                "block_types": block_types or ["OB", "FB", "FC", "DB", "UDT"],
                "flags": flags,
            },
            timeout=300,
        )

    def export_program_structure(
        self,
        project: str,
        program: str = "",
        output_file: str | Path | None = None,
    ) -> Path:
        """Export the S7 Program call hierarchy / structure."""
        if output_file is None:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            out_path = self.work_dir / "exports" / f"program_structure_{ts}.txt"
        else:
            out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        self._invoke(
            {
                "action": "export_program_structure",
                "project": project,
                "program": program,
                "output_file": str(out_path),
            }
        )
        return out_path

    def export_symbol_table(
        self,
        project: str,
        program: str = "",
        output_file: str | Path | None = None,
    ) -> tuple[Path, list[SymbolEntry]]:
        """Export the Symbol Table to .SDF and parse all entries."""
        if output_file is None:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            out_path = self.work_dir / "symbols" / f"symbols_{ts}.sdf"
        else:
            out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        self._invoke(
            {
                "action": "export_symbol_table",
                "project": project,
                "program": program,
                "output_file": str(out_path),
            }
        )
        entries = read_symbol_file(out_path) if out_path.exists() else []
        return out_path, entries

    def import_symbol_table(
        self,
        project: str,
        entries: list[SymbolEntry],
        program: str = "",
        import_mode: str = "overwrite_operand",
        backup_dir: str | Path | None = None,
        encoding: str = "auto",
    ) -> dict[str, Any]:
        """Safely import Symbol Table entries into STEP 7 Classic.

        Always creates a timestamped backup .SDF of the current symbol table before importing.
        """
        mode_map = {
            "insert": S7_SYM_IMPORT_INSERT,
            "overwrite_name": S7_SYM_IMPORT_OVERWRITE_NAME,
            "overwrite_operand": S7_SYM_IMPORT_OVERWRITE_OPERAND,
        }
        if import_mode not in mode_map:
            raise ValueError(f"Invalid import_mode '{import_mode}'. Choose from: {list(mode_map)}")

        ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        b_dir = Path(backup_dir) if backup_dir else (self.work_dir / "backups")
        b_dir.mkdir(parents=True, exist_ok=True)
        backup_file = b_dir / f"symbol_table_backup_{ts}.sdf"
        import_file = b_dir / f"symbol_table_import_{ts}.sdf"

        write_sdf_file(import_file, entries, encoding=encoding, pad_address=True)

        return self._invoke(
            {
                "action": "import_symbol_table",
                "project": project,
                "program": program,
                "input_file": str(import_file),
                "backup_file": str(backup_file),
                "flags": mode_map[import_mode],
            }
        )

    def set_address_priority(
        self,
        project: str,
        symbolic: bool = True,
        program: str = "",
    ) -> dict[str, Any]:
        """Switch STEP 7 BlockContainer AddressPriority between Absolute (2) and Symbolic (3)."""
        return self._invoke(
            {
                "action": "set_address_priority",
                "project": project,
                "program": program,
                "priority": S7_ADDR_PRIORITY_SYMBOLIC if symbolic else S7_ADDR_PRIORITY_ABSOLUTE,
            }
        )

    # ------------------------------------------------------------------
    # Fork additions (2026-12-12): backup / export / import+compile /
    # symbol-table file import. Upstream tools above are unchanged.
    # ------------------------------------------------------------------

    def backup_project(
        self,
        project: str,
        backup_root: str | Path | None = None,
    ) -> dict[str, Any]:
        """Copy a STEP 7 project folder to a timestamped backup directory.

        `project` may be a project folder, a .s7p file, or a registered
        project name (resolved to its LogPath folder). Pure file copy;
        does not touch COM registration and never downloads to a PLC.
        """
        src_dir: Path | None = None
        p = Path(project)
        if p.is_dir():
            src_dir = p
        elif p.is_file():
            src_dir = p.parent
        else:
            for proj in self.list_projects():
                if proj.name.lower() == project.lower() and proj.log_path:
                    src_dir = Path(proj.log_path)
                    break
        if src_dir is None or not src_dir.is_dir():
            raise Step7ComError(f"Project folder not found for '{project}'.")
        if not list(src_dir.glob("*.s7p")) and not list(src_dir.glob("*.S7P")):
            raise Step7ComError(f"No .s7p file in '{src_dir}'; refusing to back up a non-project folder.")

        ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        root = Path(backup_root) if backup_root else src_dir.parent
        dest = root / f"{src_dir.name}_backup_{ts}"
        if dest.exists():
            raise Step7ComError(f"Backup destination already exists: {dest}")
        shutil.copytree(src_dir, dest)
        files = [f for f in dest.rglob("*") if f.is_file()]
        return {
            "source_dir": str(src_dir),
            "backup_dir": str(dest),
            "file_count": len(files),
            "total_bytes": sum(f.stat().st_size for f in files),
        }

    def import_source_compile(
        self,
        project: str,
        source_file: str | Path,
        expected_blocks: list[str],
        program: str = "",
        source_name: str = "",
    ) -> dict[str, Any]:
        """Import an AWL source via Sources.AddManySources and Compile() it.

        Returns worker data including per-block before/after metadata and
        readback export paths. Compile() returning OK is NOT proof of
        success; callers must verify from the readback exports.
        """
        src = Path(source_file)
        if not src.is_file():
            raise Step7ComError(f"Source file does not exist: {src}")
        requested_name = source_name or src.stem
        # STEP 7 truncates source names at ~24 chars; a longer name imports
        # but cannot be found/compiled afterwards. Truncate up front.
        name = safe_source_name(requested_name)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        verify_dir = self.work_dir / "verify" / f"{name}_{ts}"
        verify_dir.mkdir(parents=True, exist_ok=True)
        result = self._invoke(
            {
                "action": "import_source_compile",
                "project": project,
                "program": program,
                "source_name": name,
                "requested_source_name": requested_name,
                "source_file": str(src),
                "expected_blocks": expected_blocks,
                "verify_dir": str(verify_dir),
                "flags": S7_GSF_DO_OVERWRITE,
            },
            timeout=300,
        )
        if isinstance(result, dict):
            result.setdefault("source_name", name)
            result["requested_source_name"] = requested_name
        return result

    def import_symbol_table_file(
        self,
        project: str,
        sdf_file: str | Path,
        program: str = "",
        import_mode: str = "overwrite_operand",
        backup_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Import an existing .sdf symbol file; worker exports a timestamped
        backup of the current symbol table first. Chinese comments in the
        .sdf must be GBK-encoded (STEP 7 reads the system codepage)."""
        mode_map = {
            "insert": S7_SYM_IMPORT_INSERT,
            "overwrite_name": S7_SYM_IMPORT_OVERWRITE_NAME,
            "overwrite_operand": S7_SYM_IMPORT_OVERWRITE_OPERAND,
        }
        if import_mode not in mode_map:
            raise ValueError(f"Invalid import_mode '{import_mode}'. Choose from: {list(mode_map)}")
        src = Path(sdf_file)
        if not src.is_file():
            raise Step7ComError(f"SDF file does not exist: {src}")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        b_dir = Path(backup_dir) if backup_dir else (self.work_dir / "backups")
        b_dir.mkdir(parents=True, exist_ok=True)
        backup_file = b_dir / f"symbol_table_backup_{ts}.sdf"
        return self._invoke(
            {
                "action": "import_symbol_table",
                "project": project,
                "program": program,
                "input_file": str(src),
                "backup_file": str(backup_file),
                "flags": mode_map[import_mode],
            }
        )
