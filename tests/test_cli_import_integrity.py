"""Guards against the dead-cross-module-import class of bug.

History: the compose-to-k3s refactor (2cffa7bb) deleted ``gb10_up``/``gb10_down``
from ``cli.gb10`` but left ``cli.setup`` doing ``from meeting_scribe.cli.gb10
import gb10_up`` inside the command body. ``ruff`` and ``<cmd> --help`` both miss
it: the import is a statement inside the callback, so it only fires on real
invocation. ``meeting-scribe up`` shipped dead and crashed with ImportError,
which is how the box lost its scribe backends with no working bring-up command.

Two layers here:
  * every command in the tree must at least load (``--help`` exits 0)
  * every absolute ``from meeting_scribe... import NAME`` in the CLI package must
    resolve to a real symbol, so a future refactor that removes a referenced
    function fails CI here instead of on the appliance.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

import meeting_scribe.cli as cli_pkg
from meeting_scribe.cli import cli

_CLI_DIR = Path(cli_pkg.__file__).parent


def _command_paths(group, prefix=()):
    """Yield the argv path of every command in the click tree."""
    for name, cmd in group.commands.items():
        path = (*prefix, name)
        yield path
        if isinstance(cmd, click.Group):
            yield from _command_paths(cmd, path)


@pytest.mark.parametrize("path", list(_command_paths(cli)), ids=lambda p: " ".join(p))
def test_every_command_loads(path):
    """``<command> --help`` exits 0, so no command fails to build at import time."""
    result = CliRunner().invoke(cli, [*path, "--help"])
    assert result.exit_code == 0, f"`{' '.join(path)} --help` failed:\n{result.output}"


def _intra_package_imports():
    """(source_file, module, name) for every absolute meeting_scribe import in cli/."""
    for py in sorted(_CLI_DIR.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            # cli/ uses absolute imports exclusively (level 0, dotted module).
            if node.level or not node.module:
                continue
            if not node.module.startswith("meeting_scribe"):
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                yield py, node.module, alias.name


_IMPORTS = list(_intra_package_imports())


@pytest.mark.parametrize(
    ("source", "module", "name"),
    _IMPORTS,
    ids=[f"{m}.{n}" for _, m, n in _IMPORTS],
)
def test_cli_cross_module_imports_resolve(source, module, name):
    """Each ``from meeting_scribe... import NAME`` in the CLI resolves.

    This is the check that would have caught the dead ``gb10_up`` import: the
    target module imports cleanly but the symbol is gone.
    """
    try:
        mod = importlib.import_module(module)
    except ImportError as exc:  # optional/runtime-only dependency, not our concern here
        pytest.skip(f"{module} not importable in test env: {exc}")
    if hasattr(mod, name):
        return
    # ``from pkg import name`` is also valid when ``name`` is a submodule, which is
    # not an attribute of ``pkg`` until imported.
    try:
        importlib.import_module(f"{module}.{name}")
        return
    except ImportError:
        pass
    pytest.fail(
        f"{source.name}: `from {module} import {name}` references a symbol that no "
        f"longer exists in {module}. Dead cross-module import."
    )
