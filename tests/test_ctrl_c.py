"""Ctrl+C for real: the program in its own process, a QuickBooks update in flight, two SIGINTs.

The first Ctrl+C must stop the run without abandoning the write that has already been sent; a second, impatient
Ctrl+C must not abandon it either. (asyncio.run() alone would turn the second one into KeyboardInterrupt and
cancel the write, leaving its outcome unknown.)
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import auto_eta_update

SRC = Path(auto_eta_update.__file__).parent.parent
TESTS = Path(__file__).parent

HELPER = r'''
import asyncio, json, sys
from datetime import datetime
from pathlib import Path

from fake_services import FakeBackend
from auto_eta_update import updater
from auto_eta_update._vendor.eta_automations.clock import FixedClock
from auto_eta_update._vendor.eta_automations.config import load_settings
from auto_eta_update._vendor.eta_automations.logging_setup import configure_logging
from auto_eta_update.csv_input import read_input

work = Path(sys.argv[1])
release = work / "release"
backend = FakeBackend()
backend.add_invoice("EBKG17208601", eta="2026-12-01", invoice_id="1")
backend.add_booking("EBKG17208601", eta="2026-12-01T00:00:00", booking_id=101)
backend.add_invoice("EBKG17208602", eta="2026-12-01", invoice_id="2")
backend.add_booking("EBKG17208602", eta="2026-12-01T00:00:00", booking_id=102)


async def slow(request):
    print("WRITING", flush=True)
    while not release.exists():
        await asyncio.sleep(0.02)
    return backend.apply_update(request)


backend.update_answers["1"] = [slow]
(work / "eta.csv").write_text(
    "Invoice No.,Customer,Carrier,Sailing,ETA\nEBKG17208601,,,,12/25/2026\nEBKG17208602,,,,12/25/2026\n")
settings = load_settings(work / ".env", env={
    "QB_CLIENT_ID": "id", "QB_CLIENT_SECRET": "secret", "QB_REALM_ID": "1234567890", "QB_REFRESH_TOKEN": "RT-1",
    "VSHIP_USER_NAME": "ops@example.com", "VSHIP_PASSWORD": "pw", "ETA_STATE_DIR": str(work / "state"),
    "ETA_OUTPUT_DIR": str(work / "out"), "ETA_MAX_PARALLEL_BOOKINGS": "1"})
configure_logging("WARNING")
code = 0
with backend.router:
    try:
        code = asyncio.run(updater.run(settings, read_input(work / "eta.csv"), assume_yes=True,
                                       clock=FixedClock(datetime(2026, 12, 14, 10, 30)))).exit_code
    except KeyboardInterrupt:
        code = 3
(work / "state.json").write_text(json.dumps({
    "first": backend.invoice_eta("EBKG17208601"), "second": backend.invoice_eta("EBKG17208602"),
    "updates": len(backend.invoice_updates), "patches": len(backend.booking_patches)}))
sys.exit(code)
'''


@pytest.mark.skipif(os.name != "posix", reason="sends SIGINT to a child process")
def test_two_ctrl_c_presses_never_abandon_a_write_in_flight(tmp_path: Path) -> None:
    helper = tmp_path / "helper.py"
    helper.write_text(HELPER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), str(TESTS)])
    env["PYTHONUNBUFFERED"] = "1"
    process = subprocess.Popen([sys.executable, str(helper), str(tmp_path)], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, env=env)
    watchdog = threading.Timer(60, process.kill)
    watchdog.start()
    lines: list[str] = []
    assert process.stdout is not None

    def read_until(text: str) -> None:
        while True:
            line = process.stdout.readline()                         # type: ignore[union-attr]
            assert line, f"the program ended before printing {text!r}:\n{''.join(lines)}"
            lines.append(line)
            if text in line:
                return

    try:
        read_until("WRITING")                                        # the first invoice update is on its way
        process.send_signal(signal.SIGINT)
        read_until("Stopping (Ctrl+C)")
        process.send_signal(signal.SIGINT)                           # impatient
        read_until("Stopping (Ctrl+C)")
        assert process.poll() is None                                # still waiting for the write in flight
        (tmp_path / "release").write_text("go")
        rest, _ = process.communicate(timeout=30)
        lines.append(rest)
    finally:
        watchdog.cancel()
        if process.poll() is None:
            process.kill()
    output = "".join(lines)
    assert process.returncode == 3, output
    assert "Traceback" not in output, output

    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state == {"first": "2026-12-25", "second": "2026-12-01", "updates": 1, "patches": 0}
    (report,) = (tmp_path / "out" / "reports").glob("eta_update_*.json")
    document = json.loads(report.read_text(encoding="utf-8"))
    assert document["stage"] == "interrupted"
    first, second = document["rows"]
    assert (first["quickbooks"], first["vship"]) == ("UPDATED", "INTERRUPTED")
    assert (second["quickbooks"], second["vship"]) == ("INTERRUPTED", "INTERRUPTED")
    assert "what had not been written yet is marked INTERRUPTED" in output
