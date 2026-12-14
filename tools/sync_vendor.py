#!/usr/bin/env python3
"""Copy (or verify) the modules AutoETAUpdate takes from ETAutomationsAPI.

AutoETAUpdate is self-contained: the QuickBooks Online and VShipCRM code it needs is a verbatim copy of
`src/eta_automations/` from https://github.com/Koilparampil/ETAutomationsAPI (branch `build-program`), kept
under `src/auto_eta_update/_vendor/eta_automations/`. Those files are never edited here. This script is the
only thing that writes them:

    python tools/sync_vendor.py --check                      verify the copies against manifest.json
    python tools/sync_vendor.py --source ../ETAutomationsAPI  re-copy from a checkout and rewrite manifest.json
    python tools/sync_vendor.py --source ../ETAutomationsAPI --check
                                                             verify the copies against that checkout as well

Hashes are SHA-256 of the file with CRLF line endings turned into LF, so a Windows checkout verifies too.
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO_ROOT / "src" / "auto_eta_update" / "_vendor" / "eta_automations"
MANIFEST = VENDOR_DIR.parent / "manifest.json"
SOURCE_PACKAGE = "src/eta_automations"
DEFAULT_REPOSITORY = "https://github.com/Koilparampil/ETAutomationsAPI"
DEFAULT_BRANCH = "build-program"

# Everything QboClient, QboAuth, VShipClient and the settings/logging/lock plumbing import (every import in
# these modules is relative, so the package works unchanged under another parent package). qbo/email.py is
# here only because QboClient.aclose() imports from it; AutoETAUpdate never sends e-mail.
FILES: tuple[str, ...] = (
    "__init__.py",
    "auth.py",
    "clock.py",
    "config.py",
    "errors.py",
    "http.py",
    "logging_setup.py",
    "models.py",
    "prompt.py",
    "run_lock.py",
    "token_store.py",
    "ui.py",
    "qbo/__init__.py",
    "qbo/auth.py",
    "qbo/client.py",
    "qbo/email.py",
    "vship/__init__.py",
    "vship/client.py",
    "vship/logic.py",
)


def normalized(data: bytes) -> bytes:
    """File content with CRLF line endings as LF (what git stores, whatever the checkout looks like)."""
    return data.replace(b"\r\n", b"\n")


def digest(data: bytes) -> str:
    return hashlib.sha256(normalized(data)).hexdigest()


def read_manifest() -> dict[str, object]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _git(source: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(source), *args], capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def _source_file(source: Path, name: str) -> Path:
    return source / SOURCE_PACKAGE / name


def check(source: Path | None) -> list[str]:
    """Problems found (empty list: the copies are intact)."""
    problems: list[str] = []
    try:
        manifest = read_manifest()
    except (OSError, ValueError) as exc:
        return [f"cannot read {MANIFEST}: {exc}"]
    recorded = manifest.get("files")
    if not isinstance(recorded, dict):
        return [f"{MANIFEST} has no 'files' object"]
    if set(recorded) != set(FILES):
        missing = sorted(set(FILES) - set(recorded))
        extra = sorted(set(recorded) - set(FILES))
        problems.append(f"manifest and tools/sync_vendor.py list different files (missing {missing}, extra {extra})")
    for name in FILES:
        path = VENDOR_DIR / name
        try:
            actual = digest(path.read_bytes())
        except OSError as exc:
            problems.append(f"{name}: cannot be read ({exc})")
            continue
        if name in recorded and actual != recorded[name]:
            problems.append(f"{name}: differs from the copy recorded in manifest.json (it was edited)")
        if source is not None:
            try:
                upstream = digest(_source_file(source, name).read_bytes())
            except OSError as exc:
                problems.append(f"{name}: cannot be read in {source} ({exc})")
                continue
            if actual != upstream:
                problems.append(f"{name}: differs from {_source_file(source, name)}")
    on_disk = {p.relative_to(VENDOR_DIR).as_posix() for p in VENDOR_DIR.rglob("*.py")}
    for name in sorted(on_disk - set(FILES)):
        problems.append(f"{name}: is in the copied package but not in the file list")
    return problems


def sync(source: Path, *, branch: str | None, repository: str) -> None:
    package = source / SOURCE_PACKAGE
    if not package.is_dir():
        raise SystemExit(f"{package} not found - give the root of an ETAutomationsAPI checkout with --source")
    commit = _git(source, "rev-parse", "HEAD")
    if not commit:
        raise SystemExit(f"{source} is not a git checkout (the source commit must be recorded)")
    dirty = _git(source, "status", "--porcelain", "--", SOURCE_PACKAGE)
    if dirty:
        raise SystemExit(f"{package} has uncommitted changes - commit or stash them first:\n{dirty}")
    if branch is None:
        current = _git(source, "rev-parse", "--abbrev-ref", "HEAD")
        branch = current if current and current != "HEAD" else DEFAULT_BRANCH
    hashes: dict[str, str] = {}
    for name in FILES:
        data = normalized(_source_file(source, name).read_bytes())
        target = VENDOR_DIR / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        hashes[name] = digest(data)
    for stale in sorted(VENDOR_DIR.rglob("*.py")):
        if stale.relative_to(VENDOR_DIR).as_posix() not in FILES:
            stale.unlink()
            print(f"removed {stale.relative_to(REPO_ROOT)} (no longer copied)")
    manifest = {
        "source": {"repository": repository, "branch": branch, "commit": commit, "package": SOURCE_PACKAGE},
        "files": hashes,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"copied {len(FILES)} files from {package} at {commit[:12]} ({branch})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", type=Path, metavar="PATH", help="root of an ETAutomationsAPI checkout")
    parser.add_argument("--check", action="store_true", help="verify only; change nothing")
    parser.add_argument("--branch", metavar="NAME", help="branch name to record (default: the checkout's branch)")
    parser.add_argument("--repository", metavar="URL", default=DEFAULT_REPOSITORY,
                        help="repository URL to record in manifest.json")
    args = parser.parse_args(argv)
    source = args.source.expanduser().resolve() if args.source is not None else None
    if args.check or source is None:
        problems = check(source)
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            return 1
        recorded = read_manifest()["source"]
        print(f"{len(FILES)} copied files are intact ({recorded})")
        return 0
    sync(source, branch=args.branch, repository=args.repository)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
