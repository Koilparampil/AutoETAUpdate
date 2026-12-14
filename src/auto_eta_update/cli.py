"""Command line of AutoETAUpdate: `auto-eta-update [INPUT_CSV] [options]` (also `python -m auto_eta_update`).

It mirrors the `eta` command of ETAutomationsAPI where the two overlap: the same settings file and state folder,
the same console and logging set-up, plan -> confirm -> apply, `--dry-run`, `--yes`, `--only`, `--limit`,
`--env-file`, `--log-level`, and the same meaning for the exit codes 0-3. Started with no arguments at all
(double-click on scripts\\auto_eta_update.bat) it opens a file picker and waits for ENTER at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import platform
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from . import __version__, updater
from ._vendor.eta_automations import ui
from ._vendor.eta_automations.clock import FixedClock
from ._vendor.eta_automations.config import Settings, load_settings, require
from ._vendor.eta_automations.errors import ConfigError
from ._vendor.eta_automations.logging_setup import configure_logging
from ._vendor.eta_automations.prompt import pending_reader
from .csv_input import InputError, read_input
from .envfile import ENV_VARIABLE, EnvFileError, absolute_state_dir, choose_env_file
from .updater import EXIT_ABORTED, EXIT_CONFIG, EXIT_CRASH, EXIT_OK

__all__ = ["build_parser", "main"]

log = logging.getLogger("eta.update")

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
PAUSE_PROMPT = "\nPress ENTER to close this window..."
NO_GUI_MESSAGE = ("No input file given and no window system available for the file picker - pass the CSV path: "
                  "auto-eta-update <file.csv>")

_EXIT_HELP = f"""exit codes:
  0  every row was applied or was already up to date (also: --dry-run finished, nothing to do)
  1  unexpected error (the traceback is printed and written to the log file)
  2  settings, sign-in, run lock or input file problem - nothing was changed
  3  stopped: declined at the prompt, not interactive without --yes, or Ctrl+C
  5  finished, but at least one row could not be fully applied - see the report

The settings file (.env) is --env-file, else the {ENV_VARIABLE} variable, else ./.env, else
../ETAutomationsAPI/.env. Use the eta tool's own .env - never a copy of it (see README).
Put INPUT_CSV before --only (--only takes several values).
Running it with no arguments at all (double-click) opens a file picker."""


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1 (got {number})")
    return number


def _log_level(value: str) -> str:
    name = value.strip().upper()
    if name not in LOG_LEVELS:
        raise argparse.ArgumentTypeError(f"invalid level {value!r} (choose from {', '.join(LOG_LEVELS)})")
    return name


def _vendored_commit() -> str:
    """The ETAutomationsAPI commit the copied QuickBooks/VShip code comes from ("" if unknown)."""
    try:
        manifest = json.loads((Path(__file__).parent / "_vendor" / "manifest.json").read_text(encoding="utf-8"))
        return str(manifest["source"]["commit"])[:12]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _version_text() -> str:
    commit = _vendored_commit()
    source = f" (QuickBooks/VShip code of ETAutomationsAPI {commit})" if commit else ""
    return f"%(prog)s {__version__}{source}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto-eta-update",
        description="Write the ETAs of a CSV file (columns: Invoice No., Customer, Carrier, Sailing, ETA) into "
                    "QuickBooks Online (the invoice's ETA field) and VShipCRM (the booking's expected arrival "
                    "date). Nothing else is changed: no e-mails, no notes, no invoice numbers. The plan is shown "
                    "first and nothing is written until you confirm.",
        epilog=_EXIT_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input_csv", nargs="?", type=Path, metavar="INPUT_CSV",
                        help="the .csv file; omitted: a file picker opens")
    parser.add_argument("--dry-run", action="store_true",
                        help="plan only: QuickBooks and VShip are read, nothing is written to them; the plan is "
                             "saved as a report")
    parser.add_argument("--yes", "-y", action="store_true", help="apply the plan without asking")
    parser.add_argument("--only", nargs="+", action="extend", metavar="INVOICE",
                        help="process only these invoice numbers (or booking numbers); exact, any case")
    parser.add_argument("--limit", type=_positive_int, metavar="N",
                        help="process only the first N rows (after --only)")
    parser.add_argument("--env-file", type=Path, metavar="PATH",
                        help="the settings file to use (the eta tool's .env)")
    parser.add_argument("--log-level", type=_log_level, metavar="LEVEL",
                        help="console log level: DEBUG, INFO, WARNING, ERROR or CRITICAL (default: ETA_LOG_LEVEL, "
                             "else INFO); the log file is always DEBUG")
    parser.add_argument("--allow-env-mismatch", action="store_true",
                        help="go on although the QB_REFRESH_TOKEN of the settings file is not the saved QuickBooks "
                             "sign-in (only when this really is the only .env on this PC)")
    parser.add_argument("--version", action="version", version=_version_text())
    return parser


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Entry point
# ════════════════════════════════════════════════════════════════════════════════════════════════
def main(argv: Sequence[str] | None = None) -> int:
    """Console script and `python -m auto_eta_update`: returns the exit code (see --help)."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    _configure_console()
    try:
        if not arguments:                      # double-click: file picker, and keep the window open at the end
            try:
                return _main(arguments)
            finally:
                _pause_before_exit()
        return _main(arguments)
    finally:
        _settle_console()


def _main(arguments: list[str]) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:                  # --help / --version (0) and usage errors (2)
        code = exc.code
        if code is None:
            return EXIT_OK
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return EXIT_CONFIG
    try:
        return _run(args)
    except KeyboardInterrupt:
        with contextlib.suppress(OSError, ValueError):
            print("\nInterrupted (Ctrl+C).", file=sys.stderr, flush=True)
        return EXIT_ABORTED
    except Exception:
        log.exception("Unexpected error - please keep the log file for the bug report")
        return EXIT_CRASH


def _run(args: argparse.Namespace) -> int:
    configure_logging(args.log_level or "INFO")
    try:
        choice = choose_env_file(args.env_file)
        settings = load_settings(choice.path)
        require(settings, "qbo", "vship")
    except EnvFileError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    except ConfigError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    settings = absolute_state_dir(settings, choice.path)
    started = _now()
    log_file = _configure_logging(args, settings, started)
    log.debug("AutoETAUpdate %s (Python %s)", __version__, platform.python_version())
    qbo = settings.qbo
    company = f"{qbo.realm_id}{' (sandbox)' if qbo.sandbox else ''}" if qbo is not None else "-"
    log.info("Settings file: %s (%s) | state folder: %s | QuickBooks company: %s", choice.path, choice.source,
             settings.run.state_dir, company)

    input_csv: Path | None = args.input_csv
    if input_csv is None:
        try:
            input_csv = ui.pick_input_file()
        except ConfigError:
            log.error("%s", NO_GUI_MESSAGE)
            return EXIT_CONFIG
        if input_csv is None:
            print("No input file selected - nothing was changed.", flush=True)
            return EXIT_ABORTED
    try:
        input_file = read_input(Path(input_csv))
    except InputError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    log.info("Read %d row(s) from %s", len(input_file.rows), input_file.path)

    result = asyncio.run(updater.run(
        settings, input_file, dry_run=args.dry_run, assume_yes=args.yes, only=args.only, limit=args.limit,
        allow_env_mismatch=args.allow_env_mismatch, clock=FixedClock(started), log_file=log_file,
    ))
    return int(result.exit_code)


def _now() -> datetime:
    """The start of the run: its id (reports, log file) and "today" for the ETA plausibility check."""
    return datetime.now()


def _configure_logging(args: argparse.Namespace, settings: Settings, started: datetime) -> Path | None:
    """Console at --log-level / ETA_LOG_LEVEL, file at DEBUG: <ETA_OUTPUT_DIR>/logs/eta_update_<run_id>.log."""
    level = args.log_level or settings.run.log_level
    path = settings.run.output_dir / "logs" / f"eta_update_{started:%Y%m%d_%H%M%S}.log"
    try:
        configure_logging(level, log_file=path)
    except OSError as exc:
        configure_logging(level)
        log.warning("Cannot write the log file %s (%s) - logging to the console only", path, exc)
        return None
    return path


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Console (the same handling as the eta command)
# ════════════════════════════════════════════════════════════════════════════════════════════════
def _configure_console() -> None:
    """stdout and stderr as UTF-8 with errors="replace" (Windows consoles and pipes)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(AttributeError, OSError, TypeError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def _settle_console() -> None:
    """Flush stdout and stderr before the exit code is returned. A stream that cannot take its output any more (a
    pipe whose reader has gone) is pointed at the null device, so the interpreter's own last flush cannot replace
    the exit code with 120."""
    for stream, process_stream in ((sys.stdout, sys.__stdout__), (sys.stderr, sys.__stderr__)):
        if stream is None:
            continue
        try:
            stream.flush()
        except (OSError, ValueError):
            if process_stream is None or stream is not process_stream:
                continue
            with contextlib.suppress(OSError, ValueError, AttributeError):
                devnull = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull, stream.fileno())
                finally:
                    os.close(devnull)


def _pause_before_exit() -> None:
    """Keep a double-clicked console window open until ENTER. After a Ctrl+C at the [y/N] prompt its reader thread
    is still waiting for a line: that ENTER closes the window, so the user is not asked twice."""
    with contextlib.suppress(EOFError, KeyboardInterrupt, OSError, RuntimeError):
        reader = pending_reader()
        if reader is None:
            input(PAUSE_PROMPT)
        else:
            print(PAUSE_PROMPT, end="", flush=True)
            reader.join()
