"""The README, .env.example, VENDORED.md and the example file say what the program does."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import auto_eta_update
from auto_eta_update import cli
from auto_eta_update._vendor.eta_automations.config import load_settings
from auto_eta_update.csv_input import read_input
from auto_eta_update.report import REPORT_COLUMNS

REPO = Path(__file__).resolve().parent.parent
SRC = Path(auto_eta_update.__file__).parent
README = (REPO / "README.md").read_text(encoding="utf-8")
ALL_SOURCE = "\n".join(p.read_text(encoding="utf-8") for p in sorted(SRC.rglob("*.py")))

# Message fragments the README's troubleshooting table quotes: each must really be produced by the code.
QUOTED_MESSAGES = [
    "No settings file (.env) was found",
    "Two settings files were found",
    "holds an older QB_REFRESH_TOKEN",
    "is not the one saved by the last run",
    "has no QB_REFRESH_TOKEN",
    "belongs to company",
    "Another ETAutomationsAPI run is in progress",
    "invalid_grant",
    "not found in QuickBooks",
    "QuickBooks invoices share DocNumber",
    "Cannot determine the QuickBooks ETA custom field",
    "QuickBooks accepted the update but the ETA custom field did not change",
    "no VShip booking matches",
    "no VShip booking is numbered",
    "is more than two years from today",
    "the header row has an ETA column and also",
    "has no column named ETA, only",
    "no booking number recognised in invoice number",
    "it may or may not have been saved; run the same file again to check",
    "no header row found",
    "is a number, not a date",
    "not updated either",
    "is not a month-first date",
]


@pytest.mark.parametrize("fragment", QUOTED_MESSAGES)
def test_messages_quoted_in_the_readme_exist(fragment: str) -> None:
    assert fragment in ALL_SOURCE
    assert fragment in README


def test_every_option_and_exit_code_is_documented() -> None:
    parser = cli.build_parser()
    for action in parser._actions:
        for option in action.option_strings:
            if option.startswith("--") and option != "--help":
                assert f"`{option}" in README, option
    for code in (0, 1, 2, 3, 5):
        assert f"| {code} |" in README
    assert "AUTO_ETA_ENV_FILE" in README and "auto_eta_update.bat" in README


def test_the_report_columns_are_documented() -> None:
    for column in REPORT_COLUMNS:
        assert f"`{column}`" in README, column


def test_env_example_names_only_real_settings_and_loads() -> None:
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    config = (SRC / "_vendor" / "eta_automations" / "config.py").read_text(encoding="utf-8")
    names = re.findall(r"^#? ?([A-Z][A-Z0-9_]+)=", text, flags=re.MULTILINE)
    assert {"QB_CLIENT_ID", "QB_CLIENT_SECRET", "QB_REALM_ID", "QB_REFRESH_TOKEN", "VSHIP_USER_NAME",
            "VSHIP_PASSWORD", "QB_ETA_DEFINITION_ID", "ETA_STATE_DIR", "ETA_OUTPUT_DIR"} <= set(names)
    for name in names:
        assert f'"{name}"' in config, f"{name} is not a setting of the copied config module"
    values = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$", text, flags=re.MULTILINE))
    settings = load_settings(REPO / ".env.example", env=values)        # every value empty: nothing configured
    assert settings.qbo is None and settings.vship is None
    assert sorted(settings.missing["qbo"]) == ["QB_CLIENT_ID", "QB_CLIENT_SECRET", "QB_REALM_ID"]


def test_the_example_file_is_a_valid_input() -> None:
    parsed = read_input(REPO / "examples" / "eta_updates_example.csv")
    assert len(parsed.rows) == 4 and all(row.actionable for row in parsed.rows) and parsed.notes == ()
    assert [row.invoice_no for row in parsed.rows][-1] == "267546688/$150/RlsR"


def test_vendored_md_matches_the_manifest() -> None:
    manifest = json.loads((SRC / "_vendor" / "manifest.json").read_text(encoding="utf-8"))
    text = (REPO / "VENDORED.md").read_text(encoding="utf-8")
    assert manifest["source"]["commit"] in text and manifest["source"]["branch"] in text
    assert f"{len(manifest['files'])} files" in text
    assert manifest["source"]["commit"][:12] in cli._vendored_commit()


def test_the_windows_launcher() -> None:
    raw = (REPO / "scripts" / "auto_eta_update.bat").read_bytes()
    assert b"\r\n" in raw and b"-m auto_eta_update %*" in raw and b'cd /d "%~dp0\\.."' in raw
    assert b"AUTO_ETA_ENV_FILE" in raw and raw.startswith(b"@echo off\r\nsetlocal\r\n")
    assert b"(" not in raw.split(b"cd /d", 1)[1], "no ( ) blocks after the comments: a file name may contain ')'"
    for line in raw.split(b"\r\n"):
        if b"AUTO_ETA_ENV_FILE=" in line:
            assert line.startswith(b"rem "), "the example path must stay commented out"


def test_the_version_is_the_same_everywhere() -> None:
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{auto_eta_update.__version__}"' in pyproject
