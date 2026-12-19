"""Detect currently open STEP 7 Classic project(s) in SIMATIC Manager (S7tgtopx.exe).

Uses Win32 EnumWindows / EnumChildWindows via ctypes (works from 64-bit Python against
32-bit S7tgtopx.exe HWNDs without extra dependencies) and matches parsed project titles
and paths against STEP 7 Classic's registered projects.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .models import ProjectInfo

# Typical SIMATIC Manager main window title:
#   "SIMATIC Manager - [ZEn01_09_STEP7__Zebra -- C:\Program Files (x86)\Siemens\Step7\Examples\zen01_09]"
#   "SIMATIC Manager - [MyProj (Component view) -- D:\PLC\MyProj]"
#   "SIMATIC Manager - [MyProj]"
_MAIN_TITLE_BRACKET_RE = re.compile(r"SIMATIC\s+Manager\s*-\s*\[(.+)\]\s*$", re.IGNORECASE)
_MAIN_TITLE_PLAIN_RE = re.compile(r"SIMATIC\s+Manager\s*-\s*(.+?)\s*$", re.IGNORECASE)

# Known view suffixes appended by SIMATIC Manager to project titles (EN / DE)
_VIEW_SUFFIX_RE = re.compile(
    r"\s*\((?:Component\s+view|Plant\s+view|Process\s+object\s+view|"
    r"Komponentensicht|Technologische\s+Sicht|Prozessobjektsicht|"
    r"Online|Offline)\)\s*$",
    re.IGNORECASE,
)

# Editor titles such as "LAD/STL/FBD - [FC1 -- MyProj\SIMATIC 300(1)\CPU 315\...]"
_EDITOR_TITLE_RE = re.compile(r"\[.+?--\s*([^\\/\[\]]+)\\", re.IGNORECASE)


@dataclass
class DetectedOpenProject:
    project_name: str
    project_path: str = ""
    raw_window_title: str = ""
    source: str = "simatic_manager_window"
    matched_registered_name: str = ""
    matched_log_path: str = ""
    pid: int = 0
    is_active_window: bool = False


@dataclass
class OpenProjectScanResult:
    simatic_manager_running: bool
    pids: list[int] = field(default_factory=list)
    window_titles: list[str] = field(default_factory=list)
    open_projects: list[DetectedOpenProject] = field(default_factory=list)


def parse_simatic_window_title(title: str) -> tuple[str, str] | None:
    """Extract (project_name, project_path) from a SIMATIC Manager main or MDI child window title.

    Returns None if the title is not a STEP 7 project window (e.g. empty, 'SIMATIC Manager', dialogs).
    """
    cleaned = title.strip()
    if not cleaned:
        return None

    # Ignore bare main window without an open project
    if cleaned.lower() in {"simatic manager", "step 7", "simatic"}:
        return None

    inner = cleaned
    m_br = _MAIN_TITLE_BRACKET_RE.search(cleaned)
    if m_br:
        inner = m_br.group(1).strip()
    elif cleaned.lower().startswith("simatic manager"):
        m_pl = _MAIN_TITLE_PLAIN_RE.search(cleaned)
        if not m_pl:
            return None
        inner = m_pl.group(1).strip()

    # Handle "ProjectName -- C:\Path\To\Project"
    if " -- " in inner:
        left, right = inner.split(" -- ", 1)
        left_clean = _VIEW_SUFFIX_RE.sub("", left).strip()
        right_clean = right.strip()
        # Filter out non-project MDI windows like "Standard Library -- C:\...\s7libs\stdlib"
        # only when clearly a library? Actually libraries can still be checked, keep path!
        # Guard against "FC1 -- Project\Station\..." from LAD/STL/FBD editor
        if "\\" in right_clean and not re.match(r"^[A-Za-z]:\\", right_clean) and not right_clean.startswith("\\\\"):
            proj_part = right_clean.split("\\", 1)[0].strip()
            if proj_part:
                return (proj_part, "")
        if left_clean:
            return (left_clean, right_clean)
        return None

    # If the title came from SIMATIC Manager main window "[ProjectName]" without path
    if m_br:
        name_clean = _VIEW_SUFFIX_RE.sub("", inner).strip()
        if name_clean and not name_clean.lower().startswith("open "):
            return (name_clean, "")

    # Check LAD/STL/FBD or Symbol Editor pattern
    m_ed = _EDITOR_TITLE_RE.search(cleaned)
    if m_ed:
        return (m_ed.group(1).strip(), "")

    return None


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(p.strip().rstrip("\\/"))) if p.strip() else ""


def _resolve_project_match(
    proj_name: str,
    proj_path: str,
    registered_projects: Iterable[ProjectInfo],
) -> tuple[str, str]:
    """Match a parsed (name, path) against STEP 7's registered projects list."""
    reg_list = list(registered_projects)
    norm_p = _norm_path(proj_path)

    # 1. Exact folder path match (most reliable)
    if norm_p:
        for reg in reg_list:
            reg_norm = _norm_path(reg.log_path)
            if reg_norm and (reg_norm == norm_p or (Path(norm_p).suffix.lower() == ".s7p" and _norm_path(str(Path(norm_p).parent)) == reg_norm)):
                return (reg.name, reg.log_path)

    # 2. Exact project name match
    for reg in reg_list:
        if reg.name.strip().lower() == proj_name.strip().lower():
            return (reg.name, reg.log_path)

    # 3. If proj_path exists on disk with an .s7p file, return it directly
    if proj_path:
        p = Path(proj_path)
        if p.exists():
            if p.is_file() and p.suffix.lower() == ".s7p":
                return (proj_name, str(p))
            if p.is_dir():
                s7p = next(p.glob("*.s7p"), None)
                if s7p:
                    return (proj_name, str(s7p))

    return ("", "")


def _get_simatic_manager_windows_win32() -> tuple[list[int], list[tuple[int, str, bool]]]:
    """Enumerate top-level and MDI child windows belonging to S7tgtopx.exe (SIMATIC Manager).

    Returns:
        (pids, list of (pid, window_title, is_main_window))
    """
    if os.name != "nt":
        return ([], [])

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010

    pid_name_cache: dict[int, str] = {}

    def get_proc_name(pid: int) -> str:
        if pid in pid_name_cache:
            return pid_name_cache[pid]
        name = ""
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if h:
            try:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    name = Path(buf.value).name.lower()
                else:
                    if psapi.GetModuleBaseNameW(h, None, buf, 512):
                        name = buf.value.lower()
            finally:
                kernel32.CloseHandle(h)
        pid_name_cache[pid] = name
        return name

    def get_window_text(hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()

    s7_pids: set[int] = set()
    windows: list[tuple[int, str, bool]] = []
    main_hwnds: list[tuple[int, int]] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_top_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname = get_proc_name(pid.value)
        if pname in {"s7tgtopx.exe", "s7kafapx.exe", "s7sympax.exe"}:
            if pname == "s7tgtopx.exe":
                s7_pids.add(pid.value)
            title = get_window_text(hwnd)
            if title:
                windows.append((pid.value, title, pname == "s7tgtopx.exe"))
            if pname == "s7tgtopx.exe":
                main_hwnds.append((pid.value, hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(enum_top_cb), 0)

    # Enumerate MDI child windows inside each SIMATIC Manager top-level window
    for pid, parent_hwnd in main_hwnds:
        child_titles: list[str] = []

        def enum_child_cb(chwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(chwnd):
                return True
            t = get_window_text(chwnd)
            if t and " -- " in t:
                child_titles.append(t)
            return True

        user32.EnumChildWindows(parent_hwnd, WNDENUMPROC(enum_child_cb), 0)
        for ct in child_titles:
            windows.append((pid, ct, False))

    return (sorted(s7_pids), windows)


def detect_open_simatic_projects(
    registered_projects: Iterable[ProjectInfo] = (),
    window_entries: list[tuple[int, str, bool]] | None = None,
    running_pids: list[int] | None = None,
) -> OpenProjectScanResult:
    """Detect currently open STEP 7 Classic project(s) from SIMATIC Manager windows.

    `window_entries` and `running_pids` can be injected for unit testing.
    """
    if window_entries is None or running_pids is None:
        pids, win_list = _get_simatic_manager_windows_win32()
    else:
        pids, win_list = running_pids, window_entries

    reg_list = list(registered_projects)
    result = OpenProjectScanResult(
        simatic_manager_running=bool(pids or win_list),
        pids=pids,
        window_titles=[t for _, t, _ in win_list],
    )

    seen_keys: set[str] = set()
    for pid, title, is_main in win_list:
        parsed = parse_simatic_window_title(title)
        if not parsed:
            continue
        p_name, p_path = parsed
        matched_name, matched_path = _resolve_project_match(p_name, p_path, reg_list)
        key = (_norm_path(matched_path or p_path) or (matched_name or p_name).lower())
        if key in seen_keys:
            continue
        seen_keys.add(key)
        result.open_projects.append(
            DetectedOpenProject(
                project_name=matched_name or p_name,
                project_path=matched_path or p_path,
                raw_window_title=title,
                source="simatic_manager_main_window" if is_main else "simatic_manager_child_window",
                matched_registered_name=matched_name,
                matched_log_path=matched_path,
                pid=pid,
                is_active_window=is_main,
            )
        )

    return result
