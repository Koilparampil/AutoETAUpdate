"""The command line: argument handling, which settings file, exit codes, double-click mode."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import DEFAULT_ENV, FAST, HEADER
from fake_services import FakeBackend

import auto_eta_update
from auto_eta_update import cli
from auto_eta_update._vendor.eta_automations import ui
from auto_eta_update._vendor.eta_automations.errors import ConfigError

SRC = Path(auto_eta_update.__file__).parent.parent
ROWS = "EBKG17208602,ACME IMPORTS,MSC,11/28/2026,12/25/2026\n"


@pytest.fixture
def workspace(tmp_path: Path, backend: FakeBackend) -> Path:
    """A folder with a .env (state and output folders inside it), one invoice + booking in the fake services
    and an input file `eta.csv`. Tests run with it as the current folder."""
    folder = tmp_path / "AutoETAUpdate"
    folder.mkdir()
    env = {**DEFAULT_ENV, **FAST, "ETA_STATE_DIR": str(tmp_path / "state"), "ETA_OUTPUT_DIR": str(tmp_path / "out")}
    (folder / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    (folder / "eta.csv").write_text(HEADER + ROWS, encoding="utf-8")
    backend.add_invoice("EBKG17208602", eta="2026-12-18")
    backend.add_booking("EBKG17208602", eta="2026-12-18T00:00:00")
    os.chdir(folder)
    return folder


def outputs(tmp_path: Path, pattern: str) -> list[Path]:
    return sorted((tmp_path / "out").glob(pattern))


# ── help, version, usage ──
def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    text = capsys.readouterr().out
    for expected in ("INPUT_CSV", "--dry-run", "--yes", "--only", "--limit", "--env-file", "--allow-env-mismatch",
                     "exit codes:", "AUTO_ETA_ENV_FILE", "no e-mails, no notes, no invoice numbers"):
        assert expected in text


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    text = capsys.readouterr().out
    assert text.startswith(f"auto-eta-update {auto_eta_update.__version__} (QuickBooks/VShip code of "
                           "ETAutomationsAPI 489b25b3cb35)")


@pytest.mark.parametrize("arguments", [["--limit", "0"], ["--limit", "x"], ["--log-level", "LOUD"], ["--nope"],
                                       ["a.csv", "b.csv"]])
def test_usage_errors(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(arguments) == 2
    assert "usage: auto-eta-update" in capsys.readouterr().err


# ── a whole run ──
def test_a_run_from_the_command_line(workspace: Path, tmp_path: Path, backend: FakeBackend,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eta.csv", "--yes"]) == 0
    assert backend.invoice_eta("EBKG17208602") == "2026-12-25"
    assert backend.booking("EBKG17208602")["expected_Arrival_Date"] == "2026-12-25T00:00:00"
    captured = capsys.readouterr()
    assert "1 row(s) updated, 0 already up to date, 0 with problems" in captured.out
    assert f"Settings file: {workspace / '.env'} (the current folder)" in captured.err
    assert "QuickBooks company: 1234567890" in captured.err
    assert "[QBO] Invoice #EBKG17208602 saved" in captured.err
    assert "[VShip] Booking EBKG17208602 (id " in captured.err

    (report,) = outputs(tmp_path, "reports/eta_update_*.csv")
    (log_file,) = outputs(tmp_path, "logs/eta_update_*.log")
    assert report.stem == log_file.stem                             # one run id for both
    log_text = log_file.read_text(encoding="utf-8")
    assert "POST https://quickbooks.api.intuit.com/v3/company/1234567890/invoice" in log_text   # DEBUG detail
    for secret in ("RT-1", "AT-1", "test-qb-client-secret", "test-vship-password", "vship-token-1"):
        assert secret not in log_text and secret not in captured.err and secret not in captured.out
    assert (tmp_path / "state" / "tokens.json").exists()


def test_dry_run(workspace: Path, tmp_path: Path, backend: FakeBackend, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eta.csv", "--dry-run"]) == 0
    assert backend.writes == [] and "Dry run: nothing was changed." in capsys.readouterr().out
    (report,) = outputs(tmp_path, "reports/eta_update_*.json")
    assert json.loads(report.read_text(encoding="utf-8"))["stage"] == "dry-run"


def test_without_yes_and_without_a_terminal_nothing_is_changed(workspace: Path, backend: FakeBackend,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eta.csv"]) == 3                               # pytest's stdin is not a terminal
    assert backend.writes == []
    assert "Not running interactively and --yes was not given" in capsys.readouterr().out


def test_rows_that_could_not_be_applied_give_exit_code_5(workspace: Path, backend: FakeBackend) -> None:
    (workspace / "eta.csv").write_text(HEADER + ROWS + "NOTTHERE1,,,,12/25/2026\n", encoding="utf-8")
    assert cli.main(["eta.csv", "-y"]) == 5
    assert backend.invoice_eta("EBKG17208602") == "2026-12-25"       # the good row was still applied


def test_only_limit_and_log_level_are_passed_on(workspace: Path, backend: FakeBackend,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    backend.add_invoice("267546627")
    backend.add_booking("267546627")
    (workspace / "eta.csv").write_text(HEADER + ROWS + "267546627,,,,12/26/2026\n", encoding="utf-8")
    assert cli.main(["eta.csv", "--yes", "--only", "267546627", "nothing", "--limit", "5",
                     "--log-level", "warning"]) == 0
    assert backend.invoice_eta("EBKG17208602") == "2026-12-18" and backend.invoice_eta("267546627") == "2026-12-26"
    assert "[QBO] Invoice" not in capsys.readouterr().err            # INFO lines are not shown at WARNING


# ── which settings file ──
def test_no_settings_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "eta.csv").write_text(HEADER + ROWS, encoding="utf-8")
    os.chdir(tmp_path)
    assert cli.main(["eta.csv", "--yes"]) == 2
    assert "No settings file (.env) was found" in capsys.readouterr().err


def test_the_eta_tools_env_next_door_is_used_without_configuration(workspace: Path, tmp_path: Path,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    sibling = tmp_path / "ETAutomationsAPI"
    sibling.mkdir()
    (workspace / ".env").rename(sibling / ".env")
    assert cli.main(["eta.csv", "--yes"]) == 0
    assert f"Settings file: {sibling / '.env'} (the eta tool's folder)" in capsys.readouterr().err
    # the rotated-token write-back target is that file, not a new one here
    assert not (workspace / ".env").exists()


def test_a_copy_next_to_the_eta_tools_env_is_refused(workspace: Path, tmp_path: Path, backend: FakeBackend,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    sibling = tmp_path / "ETAutomationsAPI"
    sibling.mkdir()
    (sibling / ".env").write_text((workspace / ".env").read_text(encoding="utf-8"), encoding="utf-8")
    assert cli.main(["eta.csv", "--yes"]) == 2
    assert "Two settings files were found" in capsys.readouterr().err and backend.requests == []
    assert cli.main(["eta.csv", "--yes", "--env-file", str(sibling / ".env")]) == 0


def test_env_file_option_and_variable(workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    elsewhere = tmp_path / "config" / "eta.env"
    elsewhere.parent.mkdir()
    (workspace / ".env").rename(elsewhere)
    assert cli.main(["eta.csv", "--dry-run", "--env-file", str(elsewhere)]) == 0
    assert f"Settings file: {elsewhere} (--env-file)" in capsys.readouterr().err
    monkeypatch.setenv("AUTO_ETA_ENV_FILE", str(elsewhere))
    assert cli.main(["eta.csv", "--dry-run"]) == 0
    assert f"Settings file: {elsewhere} (AUTO_ETA_ENV_FILE)" in capsys.readouterr().err
    assert cli.main(["eta.csv", "--dry-run", "--env-file", str(tmp_path / "missing.env")]) == 2
    assert "Settings file not found" in capsys.readouterr().err


def test_missing_and_malformed_settings(workspace: Path, backend: FakeBackend,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    env = workspace / ".env"
    original = env.read_text(encoding="utf-8")
    env.write_text(original.replace("VSHIP_PASSWORD=test-vship-password\n", ""), encoding="utf-8")
    assert cli.main(["eta.csv", "--yes"]) == 2
    assert "Missing required settings: vship needs VSHIP_PASSWORD" in capsys.readouterr().err
    env.write_text(original + "QB_MAX_CONCURRENCY=lots\n", encoding="utf-8")
    assert cli.main(["eta.csv", "--yes"]) == 2
    assert "QB_MAX_CONCURRENCY must be a whole number" in capsys.readouterr().err
    assert backend.requests == []


def test_a_relative_state_folder_is_read_from_the_env_files_folder(workspace: Path, tmp_path: Path,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    env = workspace / ".env"
    env.write_text(env.read_text(encoding="utf-8").replace(f"ETA_STATE_DIR={tmp_path / 'state'}",
                                                           "ETA_STATE_DIR=my-state"), encoding="utf-8")
    other = tmp_path / "somewhere-else"
    other.mkdir()
    (other / "eta.csv").write_text(HEADER + ROWS, encoding="utf-8")
    os.chdir(other)                                                  # started from another folder
    assert cli.main(["eta.csv", "--yes", "--env-file", str(env)]) == 0
    assert (workspace / "my-state" / "tokens.json").exists() and not (other / "my-state").exists()
    assert "ETA_STATE_DIR=my-state is not an absolute path" in capsys.readouterr().err


def test_the_sign_in_check_and_its_override(workspace: Path, tmp_path: Path, backend: FakeBackend,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "tokens.json").write_text(json.dumps({"qbo": {
        "access_token": "AT-0", "expires_at": 0.0, "refresh_token": "RT-9", "refresh_token_seed": "RT-8",
        "realm_id": "1234567890"}}), encoding="utf-8")
    assert cli.main(["eta.csv", "--yes"]) == 2
    captured = capsys.readouterr()
    assert "is not the one saved by the last run" in captured.err and "RT-9" not in captured.err
    assert backend.requests == []
    assert cli.main(["eta.csv", "--yes", "--allow-env-mismatch"]) == 0


# ── the input file ──
@pytest.mark.parametrize(("content", "message"), [
    ("EBKG17208602,ACME,MSC,x,12/25/2026\n", "no header row found"),
    ("", "the file is empty"),
])
def test_an_unusable_input_file(workspace: Path, backend: FakeBackend, capsys: pytest.CaptureFixture[str],
                                content: str, message: str) -> None:
    (workspace / "eta.csv").write_text(content, encoding="utf-8")
    assert cli.main(["eta.csv", "--yes"]) == 2
    assert message in capsys.readouterr().err and backend.requests == []


def test_a_missing_input_file(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["nothing.csv", "--yes"]) == 2
    assert "Input file not found: nothing.csv" in capsys.readouterr().err


def test_no_input_file_and_no_window_system(workspace: Path, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    def no_gui() -> None:
        raise ConfigError(ui.NO_GUI_MESSAGE)

    monkeypatch.setattr(ui, "pick_input_file", no_gui)
    assert cli.main(["--yes"]) == 2
    err = capsys.readouterr().err
    assert "pass the CSV path: auto-eta-update <file.csv>" in err and "eta run" not in err


def test_the_file_picker(workspace: Path, monkeypatch: pytest.MonkeyPatch, backend: FakeBackend,
                         capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(ui, "pick_input_file", lambda: None)         # Cancel
    assert cli.main(["--yes"]) == 3
    assert "No input file selected - nothing was changed." in capsys.readouterr().out
    monkeypatch.setattr(ui, "pick_input_file", lambda: workspace / "eta.csv")
    assert cli.main(["--yes"]) == 0 and backend.invoice_eta("EBKG17208602") == "2026-12-25"


def test_double_click_opens_the_picker_and_waits_for_enter_at_the_end(
        workspace: Path, monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(ui, "pick_input_file", lambda: workspace / "eta.csv")
    monkeypatch.setattr(builtins, "input", lambda prompt="": prompts.append(prompt) or "")
    assert cli.main([]) == 3                                         # no terminal here, so nothing is applied
    assert prompts == [cli.PAUSE_PROMPT] and backend.writes == []


def test_with_arguments_there_is_no_pause(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_prompt: str = "") -> str:
        raise AssertionError("no pause when arguments were given")

    monkeypatch.setattr(builtins, "input", fail)
    assert cli.main(["eta.csv", "--dry-run"]) == 0


# ── crashes and Ctrl+C ──
def test_ctrl_c_gives_exit_code_3(workspace: Path, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    def interrupted(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "read_input", interrupted)
    assert cli.main(["eta.csv", "--yes"]) == 3
    assert "Interrupted (Ctrl+C)." in capsys.readouterr().err


def test_an_unexpected_error_gives_exit_code_1_and_a_traceback_in_the_log(
        workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(cli, "read_input", broken)
    assert cli.main(["eta.csv", "--yes"]) == 1
    assert "Unexpected error" in capsys.readouterr().err
    (log_file,) = outputs(tmp_path, "logs/eta_update_*.log")
    assert "RuntimeError: a bug" in log_file.read_text(encoding="utf-8")


# ── the module entry point, in a fresh interpreter ──
def test_python_dash_m_and_a_light_import() -> None:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-m", "auto_eta_update", "--version"], capture_output=True, text=True,
                          env=env, check=False)
    assert done.returncode == 0 and done.stdout.startswith("auto-eta-update ")
    probe = ("import sys, auto_eta_update.cli; "
             "print(sorted(m for m in ('tkinter', 'pandas', 'numpy', 'eta_automations') if m in sys.modules))")
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr
