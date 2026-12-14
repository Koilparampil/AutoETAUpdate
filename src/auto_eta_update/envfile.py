"""Which settings file (.env) to use, and the checks that keep the shared QuickBooks sign-in intact.

AutoETAUpdate signs in to QuickBooks exactly like the eta tool (ETAutomationsAPI), with the same code, and on one
PC the two programs share ONE sign-in:

- the tokens live in `<state folder>/tokens.json` (by default `%LOCALAPPDATA%\\ETAutomationsAPI` on Windows),
  which both programs use;
- QuickBooks replaces the refresh token from time to time. The new one is saved to tokens.json and written back
  into the .env file the program was started with (`QB_REFRESH_TOKEN`). The next start compares the two: a
  `QB_REFRESH_TOKEN` that is neither the saved token nor the one it was saved from counts as "the user pasted a
  new token" and is used instead of the saved one.

With two different .env files that comparison goes wrong sooner or later: one program keeps writing the new token
into its own file, the other one then starts with a stale token, takes it for a freshly pasted one and QuickBooks
rejects it. So there must be ONE .env - the eta tool's own file, never a copy of it. `choose_env_file()` makes that
the easy path and `check_shared_sign_in()` stops a run whose .env does not match the saved sign-in.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ._vendor.eta_automations.config import Settings
from ._vendor.eta_automations.qbo.auth import STORE_KEY as QBO_STORE_KEY
from ._vendor.eta_automations.token_store import TokenStore

__all__ = [
    "ENV_VARIABLE",
    "ETA_TOOL_FOLDER",
    "EnvChoice",
    "EnvFileError",
    "SignInCheck",
    "absolute_state_dir",
    "check_shared_sign_in",
    "choose_env_file",
]

log = logging.getLogger("eta.update")

ENV_VARIABLE = "AUTO_ETA_ENV_FILE"
ETA_TOOL_FOLDER = "ETAutomationsAPI"
ALLOW_FLAG = "--allow-env-mismatch"


class EnvFileError(Exception):
    """No usable settings file; str() tells the user what to do."""


@dataclass(frozen=True, slots=True)
class EnvChoice:
    path: Path
    source: str        # how it was chosen, for the log


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def choose_env_file(cli_value: Path | None, *, environ: Mapping[str, str] | None = None,
                    cwd: Path | None = None) -> EnvChoice:
    """The .env to load: `--env-file`, else the AUTO_ETA_ENV_FILE variable, else `./.env`, else the eta tool's
    `../ETAutomationsAPI/.env` (two checkouts side by side). Raises EnvFileError when a named file does not
    exist, when nothing is found, or when both `./.env` and the eta tool's file exist and nothing says which one
    is meant (two files on one sign-in is exactly the setup that breaks it)."""
    env = os.environ if environ is None else environ
    here = Path.cwd() if cwd is None else Path(cwd)
    if cli_value is not None:
        path = Path(cli_value).expanduser()
        if not path.is_file():
            raise EnvFileError(f"Settings file not found: {path} (--env-file)")
        return EnvChoice(path.absolute(), "--env-file")
    named = (env.get(ENV_VARIABLE) or "").strip()
    if named:
        path = Path(named).expanduser()
        if not path.is_file():
            raise EnvFileError(f"Settings file not found: {path} ({ENV_VARIABLE})")
        return EnvChoice(path.absolute(), ENV_VARIABLE)

    local = here / ".env"
    sibling = here.parent / ETA_TOOL_FOLDER / ".env"
    has_local, has_sibling = local.is_file(), sibling.is_file()
    if has_local and has_sibling and not _same_file(local, sibling):
        raise EnvFileError(
            f"Two settings files were found: {local} and {sibling}.\n"
            "AutoETAUpdate and the eta tool must use ONE .env file: with two, each program writes the QuickBooks "
            "sign-in token into its own file and the other one stops working.\n"
            f"If the eta tool on this PC uses {sibling}, delete {local} (or say so each time with "
            f'--env-file "{sibling}"). To use {local} anyway, pass --env-file "{local}".')
    if has_local:
        return EnvChoice(local.absolute(), "the current folder")
    if has_sibling:
        return EnvChoice(sibling.absolute(), "the eta tool's folder")
    raise EnvFileError(
        f"No settings file (.env) was found. Looked for {local} and {sibling}.\n"
        "If you use the eta tool (ETAutomationsAPI) on this PC, point AutoETAUpdate at ITS .env file - do not "
        f'copy it: --env-file "C:\\path\\to\\{ETA_TOOL_FOLDER}\\.env" (or set {ENV_VARIABLE}, see '
        "scripts\\auto_eta_update.bat).\n"
        "Otherwise copy .env.example to .env in this folder and fill it in.")


def absolute_state_dir(settings: Settings, env_file: Path) -> Settings:
    """A relative ETA_STATE_DIR would mean a different tokens.json and run lock for every folder a program is
    started from. Read it relative to the .env file's folder (where the eta tool normally runs) and say so."""
    state_dir = settings.run.state_dir
    if state_dir.is_absolute():
        return settings
    resolved = (env_file.parent / state_dir).absolute()
    log.warning("ETA_STATE_DIR=%s is not an absolute path; using %s (relative to the folder of %s). Make it "
                "absolute in .env so that every program uses the same folder.", state_dir, resolved, env_file)
    return dataclasses.replace(settings, run=dataclasses.replace(settings.run, state_dir=resolved))


@dataclass(frozen=True, slots=True)
class SignInCheck:
    ok: bool
    message: str = ""


def check_shared_sign_in(settings: Settings, token_store: TokenStore) -> SignInCheck:
    """Compare the QB_REFRESH_TOKEN of the loaded .env with the sign-in saved in tokens.json, BEFORE any
    QuickBooks call. Anything but "the same token" means this .env is not the file the last program wrote the
    token into - a second .env, or a token pasted by hand - and going on could invalidate the sign-in of the
    other program. Token values are never part of the message."""
    qbo = settings.qbo
    if qbo is None:
        return SignInCheck(True)
    entry = token_store.get(QBO_STORE_KEY)
    saved = str((entry or {}).get("refresh_token") or "").strip()
    if not saved:
        return SignInCheck(True)                       # first sign-in with this state folder
    env_file = qbo.env_file if qbo.env_file is not None else Path(".env")
    saved_realm = str((entry or {}).get("realm_id") or "").strip()
    if saved_realm and saved_realm != str(qbo.realm_id):
        return SignInCheck(False, (
            f"The QuickBooks sign-in saved in {token_store.path} belongs to company {saved_realm}, but "
            f"{env_file} is for company {qbo.realm_id} (QB_REALM_ID). Going on would replace the saved sign-in.\n"
            "For a second company or the sandbox use a separate state folder (ETA_STATE_DIR in that .env). "
            f"If you really are switching this PC to another company, run again with {ALLOW_FLAG}."))
    current = (qbo.refresh_token or "").strip()
    if current == saved:
        return SignInCheck(True)
    seed = str((entry or {}).get("refresh_token_seed") or "").strip()
    if not current:
        what = "has no QB_REFRESH_TOKEN"
    elif current == seed:
        what = "holds an older QB_REFRESH_TOKEN (the newest one was written into a different .env file)"
    else:
        what = "holds a QB_REFRESH_TOKEN that is not the one saved by the last run"
    return SignInCheck(False, (
        f"{env_file} {what}, while a QuickBooks sign-in is saved in {token_store.path}.\n"
        "This is what a second .env file looks like - usually a COPY of the eta tool's .env. Running with it can "
        "break the QuickBooks sign-in of the other program, so nothing was done.\n"
        f'Use the eta tool\'s own .env instead: --env-file "C:\\path\\to\\{ETA_TOOL_FOLDER}\\.env" '
        f"(or set {ENV_VARIABLE}).\n"
        "If this is the only .env on this PC (for example you have just pasted a new QB_REFRESH_TOKEN into it, "
        f"or the file could not be written last time), run again with {ALLOW_FLAG}."))
