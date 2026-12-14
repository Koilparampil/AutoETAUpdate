"""envfile: one .env for AutoETAUpdate and the eta tool, and the check that notices a second one."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from fake_services import REALM

from auto_eta_update._vendor.eta_automations.config import Settings
from auto_eta_update._vendor.eta_automations.token_store import TokenStore
from auto_eta_update.envfile import (
    ENV_VARIABLE,
    EnvFileError,
    absolute_state_dir,
    check_shared_sign_in,
    choose_env_file,
)


def touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("QB_CLIENT_ID=x\n", encoding="utf-8")
    return path


# ── choose_env_file ──
def test_explicit_file_wins_over_everything(tmp_path: Path) -> None:
    here = tmp_path / "AutoETAUpdate"
    touch(here / ".env")
    touch(tmp_path / "ETAutomationsAPI" / ".env")
    named = touch(tmp_path / "elsewhere" / "eta.env")
    choice = choose_env_file(named, environ={ENV_VARIABLE: str(tmp_path / "ignored.env")}, cwd=here)
    assert (choice.path, choice.source) == (named, "--env-file")


def test_environment_variable_is_second(tmp_path: Path) -> None:
    here = tmp_path / "AutoETAUpdate"
    touch(here / ".env")
    named = touch(tmp_path / "elsewhere" / "eta.env")
    choice = choose_env_file(None, environ={ENV_VARIABLE: f"  {named}  "}, cwd=here)
    assert (choice.path, choice.source) == (named, ENV_VARIABLE)


@pytest.mark.parametrize("how", ["--env-file", ENV_VARIABLE])
def test_a_named_file_must_exist(tmp_path: Path, how: str) -> None:
    missing = tmp_path / "missing.env"
    with pytest.raises(EnvFileError, match="Settings file not found") as info:
        if how == "--env-file":
            choose_env_file(missing, environ={}, cwd=tmp_path)
        else:
            choose_env_file(None, environ={ENV_VARIABLE: str(missing)}, cwd=tmp_path)
    assert how in str(info.value) and str(missing) in str(info.value)


def test_the_current_folder(tmp_path: Path) -> None:
    here = tmp_path / "AutoETAUpdate"
    local = touch(here / ".env")
    choice = choose_env_file(None, environ={}, cwd=here)
    assert (choice.path, choice.source) == (local, "the current folder")


def test_the_eta_tools_folder_next_door_needs_no_configuration(tmp_path: Path) -> None:
    here = tmp_path / "AutoETAUpdate"
    here.mkdir()
    sibling = touch(tmp_path / "ETAutomationsAPI" / ".env")
    choice = choose_env_file(None, environ={}, cwd=here)
    assert (choice.path, choice.source) == (sibling, "the eta tool's folder")


def test_two_candidates_are_refused(tmp_path: Path) -> None:
    """./.env next to the eta tool's own .env is the copy that breaks the QuickBooks sign-in."""
    here = tmp_path / "AutoETAUpdate"
    local = touch(here / ".env")
    sibling = touch(tmp_path / "ETAutomationsAPI" / ".env")
    with pytest.raises(EnvFileError, match="Two settings files were found") as info:
        choose_env_file(None, environ={}, cwd=here)
    text = str(info.value)
    assert str(local) in text and str(sibling) in text and "ONE .env" in text and "--env-file" in text
    assert choose_env_file(local, environ={}, cwd=here).path == local          # saying which one is enough


def test_running_inside_the_eta_tools_folder_is_not_two_candidates(tmp_path: Path) -> None:
    here = tmp_path / "ETAutomationsAPI"
    local = touch(here / ".env")
    assert choose_env_file(None, environ={}, cwd=here).path == local


def test_nothing_found(tmp_path: Path) -> None:
    here = tmp_path / "AutoETAUpdate"
    here.mkdir()
    with pytest.raises(EnvFileError, match=r"No settings file \(\.env\) was found") as info:
        choose_env_file(None, environ={}, cwd=here)
    text = str(info.value)
    assert "--env-file" in text and ENV_VARIABLE in text and "do not copy it" in text and ".env.example" in text


# ── absolute_state_dir ──
def test_an_absolute_state_folder_is_kept(settings: Settings, env_file: Path) -> None:
    assert absolute_state_dir(settings, env_file) is settings


def test_a_relative_state_folder_is_read_from_the_env_files_folder(
        make_settings: Callable[..., Settings], env_file: Path, caplog: pytest.LogCaptureFixture) -> None:
    relative = make_settings(ETA_STATE_DIR="state-here")
    with caplog.at_level("WARNING", logger="eta"):
        fixed = absolute_state_dir(relative, env_file)
    assert fixed.run.state_dir == env_file.parent / "state-here"
    assert fixed.run.state_dir.is_absolute()
    assert fixed.qbo == relative.qbo and fixed.vship == relative.vship
    assert "not an absolute path" in caplog.text


# ── check_shared_sign_in ──
def entry(refresh_token: str, *, seed: str | None = None, realm: str = REALM) -> dict[str, object]:
    return {"access_token": "AT", "expires_at": 0.0, "refresh_token": refresh_token,
            "refresh_token_seed": seed if seed is not None else refresh_token, "realm_id": realm}


def test_first_sign_in_has_nothing_to_compare(settings: Settings, token_store: TokenStore) -> None:
    assert check_shared_sign_in(settings, token_store).ok
    token_store.put("vship", {"access_token": "x", "expires_at": 1.0})
    assert check_shared_sign_in(settings, token_store).ok


def test_the_env_token_is_the_saved_one(settings: Settings, token_store: TokenStore) -> None:
    token_store.put("qbo", entry("RT-1", seed="RT-0"))
    assert check_shared_sign_in(settings, token_store).ok


@pytest.mark.parametrize(("env_token", "saved", "seed", "says"), [
    ("RT-1", "RT-2", "RT-1", "holds an older QB_REFRESH_TOKEN"),           # the other .env got the new token
    ("RT-1", "RT-9", "RT-8", "is not the one saved by the last run"),      # stale copy, or pasted by hand
    (None, "RT-2", "RT-1", "has no QB_REFRESH_TOKEN"),
])
def test_a_token_that_is_not_the_saved_one_stops_the_run(
        make_settings: Callable[..., Settings], token_store: TokenStore, env_file: Path,
        env_token: str | None, saved: str, seed: str, says: str) -> None:
    token_store.put("qbo", entry(saved, seed=seed))
    check = check_shared_sign_in(make_settings(QB_REFRESH_TOKEN=env_token), token_store)
    assert not check.ok
    assert says in check.message and str(env_file) in check.message and str(token_store.path) in check.message
    assert "--allow-env-mismatch" in check.message and "--env-file" in check.message
    for secret in (saved, seed, env_token or "RT-"):
        assert secret not in check.message                   # token values are never shown


def test_a_saved_sign_in_of_another_company_stops_the_run(settings: Settings, token_store: TokenStore) -> None:
    token_store.put("qbo", entry("RT-1", realm="9999999999"))
    check = check_shared_sign_in(settings, token_store)
    assert not check.ok
    assert "belongs to company 9999999999" in check.message and REALM in check.message
    assert "ETA_STATE_DIR" in check.message and "RT-1" not in check.message
