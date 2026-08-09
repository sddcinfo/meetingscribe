"""A2 / A2a: the `meeting-scribe dev` CLI group + checkout-targeting guard."""

from __future__ import annotations

from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from meeting_scribe.cli import cli
from meeting_scribe.cli import dev as dev_mod


def test_dev_group_registered() -> None:
    result = CliRunner().invoke(cli, ["dev", "--help"])
    assert result.exit_code == 0
    for verb in (
        "install",
        "uninstall",
        "up",
        "down",
        "restart",
        "status",
        "logs",
    ):
        assert verb in result.output


def test_resolve_dev_repo_refuses_prod_clone() -> None:
    with pytest.raises(click.ClickException) as exc:
        dev_mod._resolve_dev_repo(str(dev_mod._PROD_CLONE))
    assert "prod clone" in str(exc.value)


def test_resolve_dev_repo_defaults_to_invoking_clone() -> None:
    # PROJECT_ROOT is a real meeting-scribe checkout, so the default resolves.
    repo = dev_mod._resolve_dev_repo(None)
    assert (repo / "src" / "meeting_scribe").is_dir()


def test_resolve_dev_repo_rejects_non_checkout(tmp_path: Path) -> None:
    with pytest.raises(click.ClickException) as exc:
        dev_mod._resolve_dev_repo(str(tmp_path))
    assert "checkout" in str(exc.value)


def test_assert_operator_ownership_fails_when_data_root_unwritable(monkeypatch) -> None:
    from meeting_scribe import paths

    monkeypatch.setattr(paths, "is_writable_dir", lambda _root: False)
    with pytest.raises(click.ClickException) as exc:
        dev_mod._assert_operator_ownership()
    assert "operator" in str(exc.value)
