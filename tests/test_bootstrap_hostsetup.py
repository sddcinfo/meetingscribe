"""Tests for ``meeting-scribe bootstrap`` (operator runner) + ``host-setup``.

Orchestration logic only - every git / pip / privileged subprocess call is mocked.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from meeting_scribe.cli import bootstrap as bootstrap_mod
from meeting_scribe.cli import cli
from meeting_scribe.cli import host_setup as host_setup_mod

# --------------------------------------------------------------------------
# bootstrap (the operator-context runner)
# --------------------------------------------------------------------------


class TestBootstrapRunner:
    def test_registered(self) -> None:
        assert "bootstrap" in cli.commands

    def test_clones_all_tiers_then_execs_provision(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
        console = tmp_path / "meetingscribe" / ".venv" / "bin" / "meeting-scribe"
        console.parent.mkdir(parents=True)
        console.write_text("#!/bin/sh\n")
        cloned: list[str] = []
        built: list[str] = []
        execd: list[list[str]] = []
        with (
            patch(
                "meeting_scribe.cli.bootstrap._clone_or_sync",
                side_effect=lambda n, d: cloned.append(n),
            ),
            patch(
                "meeting_scribe.cli.bootstrap._build_venv",
                side_effect=lambda n, r: built.append(n),
            ),
            patch("meeting_scribe.cli.bootstrap._install_console_shim"),
            patch("meeting_scribe.cli.bootstrap._install_autoswe"),
            patch("meeting_scribe.cli.bootstrap._ensure_lifeline"),
            patch(
                "meeting_scribe.cli.bootstrap.os.execv", side_effect=lambda p, a: execd.append(a)
            ),
        ):
            result = CliRunner().invoke(cli, ["bootstrap"])
        assert result.exit_code == 0, result.output
        # Demo pair (ordered) → sddc-cli gate → provisioning gate → autoswe best-effort.
        assert cloned == ["meetingscribe", "autosre", "sddc-cli", "provisioning", "autoswe"]
        # provisioning is asset-only (no venv); autoswe builds inside _install_autoswe.
        assert built == ["meetingscribe", "autosre", "sddc-cli"]
        # hands off to the operator console for provision.
        assert execd and execd[0][1] == "provision"

    def test_forwards_flags_to_provision(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
        console = tmp_path / "meetingscribe" / ".venv" / "bin" / "meeting-scribe"
        console.parent.mkdir(parents=True)
        console.write_text("#!/bin/sh\n")
        execd: list[list[str]] = []
        with (
            patch("meeting_scribe.cli.bootstrap._clone_or_sync"),
            patch("meeting_scribe.cli.bootstrap._build_venv"),
            patch("meeting_scribe.cli.bootstrap._install_console_shim"),
            patch("meeting_scribe.cli.bootstrap._install_autoswe"),
            patch("meeting_scribe.cli.bootstrap._ensure_lifeline"),
            patch(
                "meeting_scribe.cli.bootstrap.os.execv", side_effect=lambda p, a: execd.append(a)
            ),
        ):
            result = CliRunner().invoke(cli, ["bootstrap", "--offline", "--enable-diarization"])
        assert result.exit_code == 0, result.output
        assert "--offline" in execd[0]
        assert "--enable-diarization" in execd[0]

    def test_no_provision_skips_exec(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
        console = tmp_path / "meetingscribe" / ".venv" / "bin" / "meeting-scribe"
        console.parent.mkdir(parents=True)
        console.write_text("#!/bin/sh\n")
        with (
            patch("meeting_scribe.cli.bootstrap._clone_or_sync"),
            patch("meeting_scribe.cli.bootstrap._build_venv"),
            patch("meeting_scribe.cli.bootstrap._install_console_shim"),
            patch("meeting_scribe.cli.bootstrap._install_autoswe"),
            patch("meeting_scribe.cli.bootstrap._ensure_lifeline"),
            patch("meeting_scribe.cli.bootstrap.os.execv") as execv,
        ):
            result = CliRunner().invoke(cli, ["bootstrap", "--no-provision"])
        assert result.exit_code == 0, result.output
        execv.assert_not_called()

    def test_missing_console_errors(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
        with (
            patch("meeting_scribe.cli.bootstrap._clone_or_sync"),
            patch("meeting_scribe.cli.bootstrap._build_venv"),
            patch("meeting_scribe.cli.bootstrap._install_console_shim"),
            patch("meeting_scribe.cli.bootstrap._install_autoswe"),
            patch("meeting_scribe.cli.bootstrap._ensure_lifeline"),
        ):
            result = CliRunner().invoke(cli, ["bootstrap"])
        assert result.exit_code != 0
        assert "operator console not built" in result.output

    def test_clone_uses_versionless_public_sync(self, tmp_path: Path) -> None:
        """Public path delegates to the versionless, identity-safe clone_or_refresh."""
        calls: list[tuple] = []
        with patch(
            "meeting_scribe.cli.bootstrap.clone_or_refresh",
            side_effect=lambda n, d: calls.append((n, d)),
        ):
            bootstrap_mod._clone_or_sync("autosre", tmp_path / "autosre")
        assert calls == [("autosre", tmp_path / "autosre")]

    def test_local_seed_clones_from_checkout_not_public(self, tmp_path: Path) -> None:
        """With MEETING_SCRIBE_SEED_DIR set, the runner clones the local dev checkout."""
        seed = tmp_path / "seed"
        (seed / "autosre" / ".git").mkdir(parents=True)
        runs: list[list[str]] = []
        with (
            patch.dict("os.environ", {"MEETING_SCRIBE_SEED_DIR": str(seed)}),
            patch("meeting_scribe.cli.bootstrap._run", side_effect=lambda a, **k: runs.append(a)),
            patch("meeting_scribe.cli.bootstrap.clone_or_refresh") as public,
        ):
            bootstrap_mod._clone_or_sync("autosre", tmp_path / "autosre")
        flat = [" ".join(r) for r in runs]
        assert any(f"git clone {seed / 'autosre'}" in c for c in flat)
        public.assert_not_called()

    def test_local_seed_refreshes_existing_checkout(self, tmp_path: Path) -> None:
        """Redeploy onto an already-provisioned box hard-refreshes the existing
        checkout to the seed HEAD (regression: it used to be left stale, so the
        live :443 kept running old code after a green local-seed redeploy)."""
        seed = tmp_path / "seed"
        (seed / "autosre" / ".git").mkdir(parents=True)
        dest = tmp_path / "autosre"
        (dest / ".git").mkdir(parents=True)  # an EXISTING checkout
        runs: list[list[str]] = []
        with (
            patch.dict("os.environ", {"MEETING_SCRIBE_SEED_DIR": str(seed)}),
            patch("meeting_scribe.cli.bootstrap._run", side_effect=lambda a, **k: runs.append(a)),
            patch("meeting_scribe.cli.bootstrap.set_origin_to_public") as origin,
            patch("meeting_scribe.cli.bootstrap.clone_or_refresh") as public,
        ):
            bootstrap_mod._clone_or_sync("autosre", dest)
        flat = [" ".join(r) for r in runs]
        # It fetched from the seed PATH and moved the checkout (reset/checkout),
        # rather than leaving it as-is.
        assert any("fetch" in c and str(seed / "autosre") in c for c in flat), flat
        assert any(("reset --hard FETCH_HEAD" in c) or ("checkout -B" in c) for c in flat), flat
        public.assert_not_called()  # never the public origin/main path
        origin.assert_called_once()  # origin normalised back to public

    def test_local_seed_falls_back_to_public_when_absent(self, tmp_path: Path) -> None:
        """Seed set but no local checkout for the repo → versionless public sync."""
        calls: list[tuple] = []
        with (
            patch.dict("os.environ", {"MEETING_SCRIBE_SEED_DIR": str(tmp_path / "empty")}),
            patch(
                "meeting_scribe.cli.bootstrap.clone_or_refresh",
                side_effect=lambda n, d: calls.append((n, d)),
            ),
        ):
            bootstrap_mod._clone_or_sync("autosre", tmp_path / "autosre")
        assert calls == [("autosre", tmp_path / "autosre")]


# --------------------------------------------------------------------------
# host-setup
# --------------------------------------------------------------------------


class TestHostSetup:
    def test_registered(self) -> None:
        assert "host-setup" in cli.commands

    def test_detect_locale_env_overrides(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "MEETING_SCRIBE_COUNTRY": "GB",
                "MEETING_SCRIBE_TIMEZONE": "Europe/London",
                "MEETING_SCRIBE_LANG_PAIR": "en,de",
            },
        ):
            assert host_setup_mod.detect_locale() == ("GB", "Europe/London", "en,de")

    def test_detect_country_from_timezone(self) -> None:
        assert host_setup_mod._detect_country("America/New_York") == "US"
        assert host_setup_mod._detect_country("Asia/Tokyo") == "JP"
        assert host_setup_mod._detect_country("Australia/Sydney") == "AU"

    def test_ensure_data_root_creates_repo_root_operator_owned(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """ensure_data_root provisions /data/repos (operator-owned) for the clone
        tiers, alongside the DATA dirs - only OUR subdirs, never /data itself."""
        monkeypatch.setattr(host_setup_mod.paths, "DURABLE_DATA_ROOT", tmp_path / "data" / "ms")
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "data" / "repos"))
        created: list[str] = []
        monkeypatch.setattr(
            host_setup_mod,
            "_priv",
            lambda argv, **k: created.append(argv[-1]) or MagicMock(returncode=0),
        )
        host_setup_mod.ensure_data_root("delladmin")
        assert str(tmp_path / "data" / "repos") in created
        # never operates on /data itself
        assert "/data" not in created

    def test_apt_packages_carry_the_desktop_webrtc_stack(self) -> None:
        """The /desktop physical stream needs the whole WebRTC apt stack, and a
        dropped package ships a blank /desktop. gstreamer1.0-nice was the .132 miss:
        without webrtcbin's ICE plugin the pipeline never links the H264 payloader
        ("sendrecv can't handle caps") and no video reaches the browser. libnice10
        (a transitive lib) is NOT the plugin. Guard the full set so a future edit to
        the list cannot silently drop one again."""
        pkgs = set(host_setup_mod._APT_PACKAGES)
        required = {
            "gstreamer1.0-plugins-base",
            "gstreamer1.0-plugins-good",
            "gstreamer1.0-plugins-bad",
            "gstreamer1.0-nice",
            "gir1.2-gstreamer-1.0",
            "gir1.2-gst-plugins-base-1.0",
            "gir1.2-gst-plugins-bad-1.0",
            "x11-utils",
        }
        assert not (required - pkgs), f"host-setup missing /desktop deps: {sorted(required - pkgs)}"

    def test_configure_host_runs_every_step(self, tmp_path: Path) -> None:
        """configure_host fans out to each host-config step (all mocked)."""
        steps = [
            "_disable_oobe",
            "_install_apt_packages",
            "_configure_wifi",
            "_apply_sysctl",
            "_grant_net_bind",
            "_persist_locale",
        ]
        with (
            patch("meeting_scribe.cli.host_setup._priv", return_value=MagicMock(returncode=0)),
            patch.multiple(
                "meeting_scribe.cli.host_setup",
                **{s: MagicMock() for s in steps},
                _install_speakerphone_udev=MagicMock(),
                _install_wireplumber_no_persist=MagicMock(),
                _install_glasses_bt_ownership=MagicMock(),
                _install_helper_unit=MagicMock(),
                _ensure_avahi_for_mdns=MagicMock(),
                _ensure_hf_cache=MagicMock(),
                ensure_data_root=MagicMock(),
            ),
        ):
            host_setup_mod.configure_host("delladmin", tmp_path / "meetingscribe")
            for s in steps:
                getattr(host_setup_mod, s).assert_called_once()

    def test_configure_host_defaults_operator_to_canonical(self, tmp_path: Path) -> None:
        """With --operator omitted and MEETING_SCRIBE_OPERATOR unset, the operator
        defaults to the canonical delladmin (operator_ctx.operator_user()), NEVER
        the caller (getpass.getuser()) - the P1 that let a direct personal-login run
        classify that login as the operator."""
        import os

        with (
            patch.dict(os.environ, {}, clear=False),
            patch("meeting_scribe.cli.host_setup.getpass.getuser", return_value="fielduser"),
            patch("meeting_scribe.cli.host_setup._priv", return_value=MagicMock(returncode=0)),
            patch.multiple(
                "meeting_scribe.cli.host_setup",
                _disable_oobe=MagicMock(),
                _install_apt_packages=MagicMock(),
                _configure_wifi=MagicMock(),
                _apply_sysctl=MagicMock(),
                _install_speakerphone_udev=MagicMock(),
                _install_wireplumber_no_persist=MagicMock(),
                _install_glasses_bt_ownership=MagicMock(),
                _install_helper_unit=MagicMock(),
                _ensure_avahi_for_mdns=MagicMock(),
                _grant_net_bind=MagicMock(),
                _persist_locale=MagicMock(),
                _ensure_hf_cache=MagicMock(),
                ensure_data_root=MagicMock(),
            ),
        ):
            os.environ.pop("MEETING_SCRIBE_OPERATOR", None)
            host_setup_mod.configure_host(repo=tmp_path / "meetingscribe")

            host_setup_mod._install_glasses_bt_ownership.assert_called_once()
            assert host_setup_mod._install_glasses_bt_ownership.call_args.args[1] == "delladmin"
            host_setup_mod._ensure_hf_cache.assert_called_once_with("delladmin")
