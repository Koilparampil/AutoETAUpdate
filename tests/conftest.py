"""Shared fixtures. The tests never touch the network, the real .env or the real state folder.

- Autouse guard (same idea as the eta tool's test-suite): any socket connection to a non-loopback address and
  any DNS lookup of a non-local name raises NetworkAccessBlocked. respx mocks httpx above the socket layer, so
  mocked requests are unaffected.
- Autouse isolation: os.environ is restored after every test (load_settings() mutates it), proxy variables are
  removed, the default state-folder location (LOCALAPPDATA / XDG_STATE_HOME) points into a temp folder, the
  working directory is a temp folder, and the logging handlers of the copied code are removed again.
"""

from __future__ import annotations

import io
import ipaddress
import os
import socket
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fake_services import REALM, FakeBackend

from auto_eta_update import updater
from auto_eta_update._vendor.eta_automations.clock import FixedClock
from auto_eta_update._vendor.eta_automations.config import Settings, load_settings
from auto_eta_update._vendor.eta_automations.logging_setup import reset_logging
from auto_eta_update._vendor.eta_automations.token_store import TokenStore
from auto_eta_update.csv_input import read_input
from auto_eta_update.updater import RunResult

HEADER = "Invoice No.,Customer,Carrier,Sailing,ETA\n"
NOW = datetime(2026, 12, 14, 10, 30)          # "today" in every test: the ETAs used are a few weeks after it

DEFAULT_ENV: dict[str, str] = {
    "QB_CLIENT_ID": "test-qb-client-id",
    "QB_CLIENT_SECRET": "test-qb-client-secret",
    "QB_REALM_ID": REALM,
    "QB_REFRESH_TOKEN": "RT-1",
    "VSHIP_USER_NAME": "ops@example.com",
    "VSHIP_PASSWORD": "test-vship-password",
}

# QuickBooks allows 10 requests a second and the client stays below that; the fake services need no such care.
FAST: dict[str, str] = {"QB_MAX_CALLS_PER_SECOND": "100000", "QB_MAX_CALLS_PER_MINUTE": "1000000"}

_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})


class NetworkAccessBlocked(RuntimeError):
    """A test tried to reach the network."""


def _host_text(host: object) -> str:
    if isinstance(host, (bytes, bytearray)):
        return bytes(host).decode("ascii", "replace")
    return "" if host is None else str(host)


def _is_loopback(host: object) -> bool:
    text = _host_text(host).strip().strip("[]").lower()
    if text in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(text.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _is_ip_literal(host: object) -> bool:
    try:
        ipaddress.ip_address(_host_text(host).strip().strip("[]").split("%", 1)[0])
    except ValueError:
        return False
    return True


def _check_address(address: object) -> None:
    if isinstance(address, (str, bytes, bytearray)):
        return
    if isinstance(address, tuple) and address and _is_loopback(address[0]):
        return
    raise NetworkAccessBlocked(f"network access blocked in tests: connect to {address!r}")


@pytest.fixture(autouse=True)
def _isolation(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    saved_environ = os.environ.copy()
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith(("QB_", "VSHIP_", "ETA_", "AUTO_ETA_")):
            monkeypatch.delenv(name, raising=False)
    default_state = tmp_path_factory.mktemp("default-state-home")
    monkeypatch.setenv("XDG_STATE_HOME", str(default_state))
    monkeypatch.setenv("LOCALAPPDATA", str(default_state))
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self: socket.socket, address: Any) -> None:
        _check_address(address)
        return real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _check_address(address)
        return real_connect_ex(self, address)

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> socket.socket:
        _check_address(address)
        return real_create_connection(address, *args, **kwargs)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host is not None and _host_text(host) and not (_is_loopback(host) or _is_ip_literal(host)):
            raise NetworkAccessBlocked(f"network access blocked in tests: DNS lookup of {_host_text(host)!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    try:
        yield
    finally:
        reset_logging()
        if os.environ != saved_environ:
            os.environ.clear()
            os.environ.update(saved_environ)


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command line starts its runs at NOW too."""
    monkeypatch.setattr("auto_eta_update.cli._now", lambda: NOW)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Retries of the copied HTTP layer do not wait; returns the delays it asked for."""
    delays: list[float] = []

    async def no_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("auto_eta_update._vendor.eta_automations.http._sleep", no_sleep)
    return delays


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def output_dir(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    """The .env the settings are "loaded from" (the QuickBooks refresh token is written back into it)."""
    path = tmp_path / ".env"
    path.write_text("".join(f"{name}={value}\n" for name, value in {**DEFAULT_ENV, **FAST}.items()),
                    encoding="utf-8")
    return path


@pytest.fixture
def make_settings(env_file: Path, state_dir: Path, output_dir: Path) -> Callable[..., Settings]:
    """make_settings(QB_ETA_DEFINITION_ID="5", VSHIP_PASSWORD=None, ...) -> Settings, without reading os.environ."""

    def _make(env: Mapping[str, Any] | None = None, **overrides: Any) -> Settings:
        values: dict[str, Any] = {"ETA_STATE_DIR": str(state_dir), "ETA_OUTPUT_DIR": str(output_dir),
                                  **DEFAULT_ENV, **FAST}
        values.update(env or {})
        values.update(overrides)
        return load_settings(env_file, env={k: str(v) for k, v in values.items() if v is not None})

    return _make


@pytest.fixture
def settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings()


@pytest.fixture
def token_store(state_dir: Path) -> TokenStore:
    return TokenStore(state_dir / "tokens.json")


@pytest.fixture
def backend() -> Iterator[FakeBackend]:
    fake = FakeBackend()
    with fake.router:
        yield fake


RunFile = Callable[..., Awaitable[tuple[RunResult, str]]]


@pytest.fixture
def run_file(settings: Settings, tmp_path: Path) -> RunFile:
    """await run_file("EBKG1,..,12/25/2026\\n", yes=True) -> (RunResult, console text). The text is the data
    rows; the standard header is added unless header=False."""

    async def _run(rows: str, *, header: bool = True, yes: bool = True, use: Settings | None = None,
                   **kwargs: Any) -> tuple[RunResult, str]:
        path = tmp_path / "eta.csv"
        path.write_text((HEADER if header else "") + rows, encoding="utf-8")
        out = io.StringIO()
        kwargs.setdefault("is_tty", lambda: False)
        kwargs.setdefault("clock", FixedClock(NOW))
        result = await updater.run(use or settings, read_input(path), assume_yes=yes, out=out, **kwargs)
        return result, out.getvalue()

    return _run
