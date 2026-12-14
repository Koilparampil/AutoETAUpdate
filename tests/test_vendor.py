"""The code copied from ETAutomationsAPI is exactly what was copied, complete, and needs nothing extra."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

import auto_eta_update

REPO = Path(__file__).resolve().parent.parent
VENDOR = Path(auto_eta_update.__file__).parent / "_vendor"
PACKAGE = VENDOR / "eta_automations"
ALLOWED_THIRD_PARTY = {"httpx", "dotenv"}


def sync_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sync_vendor", REPO / "tools" / "sync_vendor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_copies_are_byte_for_byte_what_the_manifest_recorded() -> None:
    tool = sync_tool()
    assert tool.check(None) == []


def test_the_manifest_names_its_source() -> None:
    manifest = json.loads((VENDOR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["source"] == {
        "repository": "https://github.com/Koilparampil/ETAutomationsAPI",
        "branch": "build-program",
        "commit": "489b25b3cb35c57e02659f253d3c58f829e00292",
        "package": "src/eta_automations",
    }
    tool = sync_tool()
    assert sorted(manifest["files"]) == sorted(tool.FILES)
    assert all(len(digest) == 64 for digest in manifest["files"].values())


def test_an_edited_copy_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = sync_tool()
    copy = tmp_path / "eta_automations"
    for name in tool.FILES:
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        (copy / name).write_bytes((PACKAGE / name).read_bytes())
    monkeypatch.setattr(tool, "VENDOR_DIR", copy)
    assert tool.check(None) == []
    (copy / "clock.py").write_bytes((copy / "clock.py").read_bytes().replace(b"\n", b"\r\n"))
    assert tool.check(None) == []                                   # a Windows checkout (CRLF) is the same file
    (copy / "qbo" / "client.py").write_text((copy / "qbo" / "client.py").read_text(encoding="utf-8") + "\n# x\n",
                                            encoding="utf-8")
    (copy / "extra.py").write_text("x = 1\n", encoding="utf-8")
    assert tool.check(None) == [
        "qbo/client.py: differs from the copy recorded in manifest.json (it was edited)",
        "extra.py: is in the copied package but not in the file list",
    ]


def test_every_copied_module_imports() -> None:
    tool = sync_tool()
    for name in tool.FILES:
        dotted = name.removesuffix(".py").removesuffix("/__init__").removesuffix("__init__").replace("/", ".")
        full = "auto_eta_update._vendor.eta_automations" + (f".{dotted}" if dotted else "")
        importlib.import_module(full.rstrip("."))


def test_the_copied_code_imports_only_itself_the_standard_library_httpx_and_dotenv() -> None:
    """Nothing of the eta tool that was left behind (pipeline, carriers, pandas) is needed."""
    tool = sync_tool()
    copied = {name.removesuffix(".py") for name in tool.FILES}
    for name in tool.FILES:
        path = PACKAGE / name
        package_parts = name.split("/")[:-1]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in sys.stdlib_module_names or top in ALLOWED_THIRD_PARTY, f"{name}: import {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    top = (node.module or "").split(".")[0]
                    assert top in sys.stdlib_module_names or top in ALLOWED_THIRD_PARTY, f"{name}: from {node.module}"
                    continue
                base = package_parts[: len(package_parts) - (node.level - 1)]
                targets = ([*base, *node.module.split(".")] if node.module
                           else [*base])
                candidates = ["/".join(targets), "/".join([*targets, "__init__"])] if targets else ["__init__"]
                if not node.module:      # `from . import x`: x is a module or a name of the package
                    candidates += ["/".join([*base, alias.name]) for alias in node.names]
                assert any(c in copied for c in candidates), f"{name}: relative import of {node.module} is not copied"


def test_the_program_has_no_dependency_beyond_httpx_and_dotenv() -> None:
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    block = text.split("dependencies = [", 1)[1].split("]", 1)[0]
    names = sorted(line.strip().strip('",').split(">")[0].split("<")[0] for line in block.splitlines()
                   if line.strip().startswith('"'))
    assert names == ["httpx", "python-dotenv"]
