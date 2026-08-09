"""PipeWire virtual-mic command construction (dry-run, no graph touched)."""

from __future__ import annotations

from sovereignsight_hub.pipewire_mic import PipeWireVirtualMic


def _mic() -> PipeWireVirtualMic:
    return PipeWireVirtualMic(
        source_node="sovereignsight_go3_mic",
        sink_node="sovereignsight_go3_mic_in",
        sample_rate=16000,
        channels=1,
        dry_run=True,
    )


def test_loopback_argv_presents_a_named_source():
    argv = _mic().loopback_argv()
    assert argv[0] == "pw-loopback"
    joined = " ".join(argv)
    assert "node.name=sovereignsight_go3_mic " in joined
    assert "media.class=Audio/Source" in joined
    assert "media.class=Audio/Sink" in joined
    assert "audio.rate=16000" in joined


def test_feed_argv_targets_the_sink():
    argv = _mic().feed_argv()
    assert argv[:2] == ["pw-cat", "--playback"]
    assert "--target=sovereignsight_go3_mic_in" in argv
    assert "--rate=16000" in argv
    assert "--format=s16" in argv


def test_dry_run_write_counts_bytes_without_spawning():
    mic = _mic()
    mic.start()  # dry-run: logs, spawns nothing
    mic.write(b"\x00" * 100)
    mic.write(b"")  # empty is a no-op
    assert mic.bytes_written == 100
    mic.stop()
