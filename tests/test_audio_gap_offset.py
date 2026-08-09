"""After a >10s reconnection gap the parent byte counter must match the file.

`AudioWriter` (child process) fills a long reconnection gap with silence; the
parent `AudioWriterProcess` only forwarded the chunk and counted `len(pcm)`, so
its `total_bytes`/`current_offset` (which feed the ASR sample-offset alignment)
fell short by the gap, mis-stamping every later transcript. The shared
`reconnection_gap_bytes` keeps both sides in lockstep.
"""

from __future__ import annotations

import os
import time

from meeting_scribe.storage_audio import AudioWriterProcess, reconnection_gap_bytes

BPS = 32000  # 16 kHz s16le


def test_gap_bytes_pure_function():
    # No gap before the 3rd chunk, or below the 10s threshold, or with no prior.
    assert (
        reconnection_gap_bytes(
            elapsed_ms=100, last_elapsed_ms=0, pcm_len=320, bytes_per_sec=BPS, chunk_count=5
        )
        == 0
    )
    assert (
        reconnection_gap_bytes(
            elapsed_ms=100, last_elapsed_ms=50, pcm_len=320, bytes_per_sec=BPS, chunk_count=5
        )
        == 0
    )
    assert (
        reconnection_gap_bytes(
            elapsed_ms=15000, last_elapsed_ms=100, pcm_len=320, bytes_per_sec=BPS, chunk_count=1
        )
        == 0
    )
    # A real >10s jump from the 3rd chunk onward inserts proportional silence.
    g = reconnection_gap_bytes(
        elapsed_ms=15000, last_elapsed_ms=100, pcm_len=320, bytes_per_sec=BPS, chunk_count=2
    )
    assert g > 0 and g % 2 == 0  # aligned to s16le


def _drain_to_disk(path, expected_bytes, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path) and os.path.getsize(path) == expected_bytes:
            return
        time.sleep(0.02)


def test_parent_total_bytes_tracks_file_across_a_gap(tmp_path):
    path = tmp_path / "recording.pcm"
    writer = AudioWriterProcess(path, sample_rate=16000)
    writer.start()
    try:
        chunk = b"\x01\x00" * 160  # 320 bytes = 10ms
        writer.write_at(chunk, 0)
        writer.write_at(chunk, 100)
        writer.write_at(chunk, 15000)  # >10s jump from the 3rd chunk -> gap-fill
        expected = writer.total_bytes
        _drain_to_disk(str(path), expected)
    finally:
        writer.close()

    on_disk = os.path.getsize(str(path))
    assert expected == on_disk, f"parent counter {expected} != file size {on_disk}"
    # And the gap really happened (file is far larger than 3 bare chunks).
    assert on_disk > 3 * 320
