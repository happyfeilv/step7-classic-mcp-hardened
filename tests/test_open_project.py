"""Tests for SIMATIC Manager open-project window detection and auto-attach."""

from step7_mcp.models import ProjectInfo
from step7_mcp.open_project import detect_open_simatic_projects, parse_simatic_window_title


def test_parse_simatic_window_titles():
    assert parse_simatic_window_title("SIMATIC Manager") is None
    assert parse_simatic_window_title("") is None

    assert parse_simatic_window_title(
        r"SIMATIC Manager - [ZEn01_09_STEP7__Zebra -- C:\Program Files (x86)\Siemens\Step7\Examples\zen01_09]"
    ) == ("ZEn01_09_STEP7__Zebra", r"C:\Program Files (x86)\Siemens\Step7\Examples\zen01_09")

    assert parse_simatic_window_title(
        r"SIMATIC Manager - [Line1_Conv (Component view) -- D:\PLC\Line1_Conv]"
    ) == ("Line1_Conv", r"D:\PLC\Line1_Conv")

    assert parse_simatic_window_title(
        r"SIMATIC Manager - [Anlage_A (Komponentensicht) -- D:\S7\Anlage_A]"
    ) == ("Anlage_A", r"D:\S7\Anlage_A")

    assert parse_simatic_window_title(
        r"Line2_Pack -- D:\PLC\Line2_Pack"
    ) == ("Line2_Pack", r"D:\PLC\Line2_Pack")

    assert parse_simatic_window_title(
        r"LAD/STL/FBD - [FC1 -- Line1_Conv\SIMATIC 300(1)\CPU 315-2 DP\S7 Program(1)\Blocks]"
    ) == ("Line1_Conv", "")


def test_detect_open_projects_matches_registered_and_deduplicates():
    registered = [
        ProjectInfo(
            name="ZEn01_09_STEP7__Zebra",
            log_path=r"C:\Program Files (x86)\Siemens\Step7\Examples\zen01_09",
        ),
        ProjectInfo(
            name="ZEn01_10_STEP7__Com_SFB",
            log_path=r"C:\Program Files (x86)\Siemens\Step7\Examples\zen01_10",
        ),
    ]
    mock_windows = [
        (
            1234,
            r"SIMATIC Manager - [ZEn01_09_STEP7__Zebra (Component view) -- C:\Program Files (x86)\Siemens\Step7\Examples\zen01_09]",
            True,
        ),
        # Duplicate child window of the same active project
        (
            1234,
            r"ZEn01_09_STEP7__Zebra -- C:\Program Files (x86)\Siemens\Step7\Examples\zen01_09",
            False,
        ),
        # Second open MDI project tab
        (
            1234,
            r"ZEn01_10_STEP7__Com_SFB -- C:\Program Files (x86)\Siemens\Step7\Examples\zen01_10",
            False,
        ),
    ]

    scan = detect_open_simatic_projects(
        registered_projects=registered,
        window_entries=mock_windows,
        running_pids=[1234],
    )
    assert scan.simatic_manager_running is True
    assert len(scan.open_projects) == 2
    assert scan.open_projects[0].project_name == "ZEn01_09_STEP7__Zebra"
    assert scan.open_projects[0].is_active_window is True
    assert scan.open_projects[0].matched_registered_name == "ZEn01_09_STEP7__Zebra"
    assert scan.open_projects[1].project_name == "ZEn01_10_STEP7__Com_SFB"
    assert scan.open_projects[1].is_active_window is False


def test_detect_when_simatic_manager_not_running():
    scan = detect_open_simatic_projects(
        registered_projects=[],
        window_entries=[],
        running_pids=[],
    )
    assert scan.simatic_manager_running is False
    assert scan.open_projects == []
