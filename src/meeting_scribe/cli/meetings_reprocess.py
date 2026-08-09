"""Meeting reprocess commands (reprocess / full-reprocess / reprocess-summaries),
extracted from cli/meetings.py to keep it under the size ceiling.

Registers on the shared ``cli`` group by import side-effect; cli/meetings.py
imports this module at its bottom. Shared helpers (_default_*_url +
_resolve_meeting_ids) are imported by value from the parent module, which
defines them before the bottom import runs.
"""

from __future__ import annotations

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli
from meeting_scribe.cli.meetings import (
    _default_asr_url,
    _default_diarize_url,
    _default_translate_url,
    _resolve_meeting_ids,
)


@cli.command()
@click.option(
    "--meeting-id",
    "-m",
    "meeting_ids",
    multiple=True,
    help=(
        "Specific meeting id (repeatable). Also accepts `-m -` to read ids "
        "from stdin and `-m @file.txt` to read from a file. Default: all meetings."
    ),
)
@click.option(
    "--vllm-url", default=_default_translate_url, help="vLLM endpoint for summary generation"
)
def reprocess(meeting_ids: tuple[str, ...], vllm_url: str) -> None:
    """Re-process meetings: regenerate AI summaries.

    Re-runs summary generation on completed meetings. Useful after
    model upgrades or when processing was interrupted.

    Pipe from `library ls --ids-only` for batch runs:
        meeting-scribe library ls --state complete --max-events 300 --ids-only \\
          | meeting-scribe reprocess -m -
    """
    import asyncio

    from meeting_scribe.summary import generate_summary

    meetings_dir = paths.meetings_dir()
    if not meetings_dir.exists():
        click.secho("No meetings directory found.", fg="red")
        return

    dirs = _resolve_meeting_ids(meeting_ids, meetings_dir, require_explicit=False)
    if not dirs:
        click.echo("No meetings matched.")
        return

    click.echo(f"Re-processing {len(dirs)} meeting(s)...")

    for meeting_dir in dirs:
        mid = meeting_dir.name
        journal = meeting_dir / "journal.jsonl"
        if not journal.exists():
            click.echo(f"  {mid}: no journal, skipping")
            continue

        existing_summary = meeting_dir / "summary.json"
        if existing_summary.exists():
            click.echo(f"  {mid}: summary already exists, regenerating...")
        else:
            click.echo(f"  {mid}: generating summary...")

        from meeting_scribe.server_support.summary_status import (
            SummaryStatus,
            classify_summary_error,
            next_attempt_id,
            write_status,
        )

        attempt = next_attempt_id(meeting_dir)
        write_status(
            meeting_dir,
            SummaryStatus.GENERATING,
            attempt_id=attempt,
            journal_path=journal,
        )
        try:
            summary = asyncio.run(generate_summary(meeting_dir, vllm_url=vllm_url))
            if isinstance(summary, dict) and "error" in summary:
                code = classify_summary_error(summary)
                write_status(
                    meeting_dir,
                    SummaryStatus.ERROR,
                    attempt_id=attempt,
                    journal_path=journal,
                    error_code=code,
                )
                click.secho(f"  {mid}: {code.value}", fg="yellow")
            else:
                write_status(
                    meeting_dir,
                    SummaryStatus.COMPLETE,
                    attempt_id=attempt,
                    journal_path=journal,
                )
                topics = len(summary.get("topics", []))
                actions = len(summary.get("action_items", []))
                click.secho(f"  {mid}: {topics} topics, {actions} action items", fg="green")
        except Exception as e:
            code = classify_summary_error(e)
            write_status(
                meeting_dir,
                SummaryStatus.ERROR,
                attempt_id=attempt,
                journal_path=journal,
                error_code=code,
            )
            click.secho(f"  {mid}: failed ({code.value})", fg="red")

    click.secho("Re-processing complete!", fg="green")


@cli.command("full-reprocess")
@click.option(
    "--meeting-id",
    "-m",
    "meeting_ids",
    multiple=True,
    required=True,
    help=(
        "Meeting id to fully reprocess (repeatable). Also accepts `-m -` "
        "to read from stdin and `-m @file.txt` to read from a file. "
        "Required - full-reprocess never operates on the whole library silently."
    ),
)
@click.option("--asr-url", default=_default_asr_url, help="ASR endpoint")
@click.option("--translate-url", default=_default_translate_url, help="Translation endpoint")
@click.option(
    "--diarize-url",
    default=_default_diarize_url,
    help=(
        "Diarize (pyannote) endpoint. Defaults to the live runtime-config "
        "resolution, then the chart-pinned ClusterIP. Pass an empty string to "
        "skip speaker diarization."
    ),
)
@click.option(
    "--expected-speakers",
    type=click.IntRange(1, 12),
    default=None,
    help=(
        "Pin the speaker count when known. Constrains pyannote per-chunk "
        "and forces the cluster collapse to exactly N speakers."
    ),
)
@click.option(
    "--asr-temperature",
    type=float,
    default=0.01,
    show_default=True,
    help=(
        "Sampling temperature for the Qwen3-ASR call (chat path). "
        "Default 0.01 matches the live ASR backend; set to 0.0 for "
        "maximally deterministic decoding."
    ),
)
@click.option(
    "--translate-temperature",
    type=float,
    default=0.1,
    show_default=True,
    help=(
        "Sampling temperature for the translation vLLM call. "
        "Default 0.1 matches the prior hardcoded value; lower values "
        "(0.0-0.05) make A/B comparisons more deterministic."
    ),
)
@click.option(
    "--seed",
    type=int,
    default=None,
    help=(
        "Integer seed forwarded as the vLLM ``seed`` field on the "
        "chat-completions body for both ASR and translation. Required "
        "for byte-comparable reruns when comparing experimental "
        "changes; omitted by default (live behaviour)."
    ),
)
def full_reprocess(
    meeting_ids: tuple[str, ...],
    asr_url: str,
    translate_url: str,
    diarize_url: str,
    expected_speakers: int | None,
    asr_temperature: float,
    translate_temperature: float,
    seed: int | None,
) -> None:
    """Fully reprocess one or more meetings - re-run ASR + translation on raw audio.

    Reads the raw PCM recording, re-transcribes with Qwen3-ASR,
    translates all segments, and regenerates timeline + summary for
    each meeting. Original journal is backed up as journal.jsonl.bak.

    Examples:
      meeting-scribe full-reprocess -m 415bfa55
      meeting-scribe full-reprocess -m 415bfa55 -m dba10719
      meeting-scribe library ls --state complete --max-events 50 --ids-only \\
        | meeting-scribe full-reprocess -m -     # rescue suspected ASR failures
    """
    import asyncio
    import json as _json

    from meeting_scribe.config import ServerConfig
    from meeting_scribe.reprocess import reprocess_meeting
    from meeting_scribe.storage import MeetingStorage

    meetings_dir = paths.meetings_dir()
    dirs = _resolve_meeting_ids(meeting_ids, meetings_dir, require_explicit=True)

    # The CLI reprocess path runs outside the server process, so we
    # build a standalone MeetingStorage rooted at the same meetings
    # directory. transition_state() only touches meta.json + an
    # in-process journal registry, so the fresh instance is safe
    # even if the live server is also running (both serialize via
    # per-file writes).
    storage = MeetingStorage(ServerConfig(meetings_dir=meetings_dir))

    successes = 0
    failures: list[tuple[str, str]] = []

    for meeting_dir in dirs:
        meeting_id = meeting_dir.name
        pcm = meeting_dir / "audio" / "recording.pcm"
        if not pcm.exists():
            click.secho(f"{meeting_id}: no recording.pcm found - skipping.", fg="yellow")
            failures.append((meeting_id, "no recording.pcm"))
            continue

        duration_s = pcm.stat().st_size / (16000 * 2)

        # Read languages per meeting - mixing e.g. ja/en and it/en in
        # one batch must still respect each meeting's original config.
        # Length-1 (monolingual) meetings are respected too - reprocess
        # skips the translation pass end-to-end.
        meta_path = meeting_dir / "meta.json"
        language_pair: list[str] = ["en", "ja"]
        if meta_path.exists():
            try:
                meta_data = _json.loads(meta_path.read_text())
                lp = meta_data.get("language_pair", ["en", "ja"])
                from meeting_scribe.languages import is_valid_languages

                if isinstance(lp, list) and is_valid_languages(lp):
                    language_pair = list(lp)
            except Exception:
                pass

        click.secho(f"Full reprocess: {meeting_id}", fg="cyan", bold=True)
        click.echo(f"  Audio: {duration_s:.0f}s ({pcm.stat().st_size / 1024 / 1024:.0f}MB)")
        click.echo(f"  ASR: {asr_url}")
        click.echo(f"  Translation: {translate_url}")
        click.echo(f"  Diarize: {diarize_url or '(skipped)'}")
        click.echo(f"  Languages: {'/'.join(language_pair)}")
        click.echo(
            f"  Determinism: asr_temp={asr_temperature} "
            f"translate_temp={translate_temperature} "
            f"seed={seed if seed is not None else 'none'}"
        )

        def on_progress(step: int, total: int, msg: str) -> None:
            click.echo(f"  [{step}/{total}] {msg}")

        # Coarse GPU admission, matching the HTTP reprocess endpoint: a live
        # prod meeting holds the lease, so this offline reprocess yields (or
        # is refused) rather than oversubscribing the shared GPU. The
        # per-backend-client layer re-checks the lease mid-call, so a meeting
        # that starts after we acquire still preempts the in-flight work.
        async def _run(meeting_dir=meeting_dir, language_pair=language_pair):
            from meeting_scribe.runtime.gpu_admission import gpu_admission

            async with gpu_admission().session("reprocess"):
                return await reprocess_meeting(
                    meeting_dir,
                    storage,
                    asr_url=asr_url,
                    translate_url=translate_url,
                    diarize_url=diarize_url,
                    language_pair=language_pair,
                    on_progress=on_progress,
                    expected_speakers=expected_speakers,
                    asr_temperature=asr_temperature,
                    translate_temperature=translate_temperature,
                    seed=seed,
                )

        try:
            result = asyncio.run(_run())
        except Exception as e:
            from meeting_scribe.runtime.gpu_admission import AdmissionRefused

            if isinstance(e, AdmissionRefused):
                click.secho(
                    f"  GPU busy: production is recording, reprocess yields. ({e})",
                    fg="yellow",
                )
                failures.append((meeting_id, "gpu_busy"))
                continue
            click.secho(f"  Crashed: {e}", fg="red")
            failures.append((meeting_id, str(e)))
            continue

        if "error" in result:
            click.secho(f"  Error: {result['error']}", fg="red")
            failures.append((meeting_id, result["error"]))
            continue

        click.secho(
            f"  Done: {result['segments']} segments, {result['translated']} translated, "
            f"{result.get('speakers', 0)} speakers, "
            f"summary={'yes' if result.get('has_summary') else 'no'}",
            fg="green",
        )
        successes += 1
        click.echo()

    if len(dirs) > 1:
        click.echo()
        click.secho("─" * 72, fg="cyan")
        click.secho(
            f"Full reprocess complete: {successes} ok, {len(failures)} failed",
            fg="green" if not failures else "yellow",
            bold=True,
        )
        for mid, reason in failures:
            click.echo(f"  {mid}  {reason}")


@cli.command("reprocess-summaries")
@click.option(
    "--dry-run", is_flag=True, help="List meetings that would be processed without calling the LLM"
)
@click.option(
    "--resume", is_flag=True, help="Skip meetings already processed (from checkpoint state)"
)
@click.option("--vllm-url", default=_default_translate_url, help="vLLM endpoint URL")
def reprocess_summaries(dry_run: bool, resume: bool, vllm_url: str) -> None:
    """Regenerate all meeting summaries with the v2 schema.

    Processes each completed meeting sequentially. Backs up existing summaries,
    validates v2 output before replacing, and checkpoints progress for resumability.
    """
    import asyncio
    import json as _json
    import shutil

    from meeting_scribe.config import ServerConfig
    from meeting_scribe.summary import generate_summary

    config = ServerConfig.from_env()
    meetings_dir = config.meetings_dir
    state_path = meetings_dir / "reprocess-state.json"

    if not meetings_dir.exists():
        click.secho("No meetings directory found", fg="red")
        raise SystemExit(1)

    done_ids: set[str] = set()
    if resume and state_path.exists():
        with open(state_path) as f:
            state = _json.load(f)
            done_ids = set(state.get("completed", []))
        click.echo(f"Resuming: {len(done_ids)} meetings already processed")

    candidates = []
    for d in sorted(meetings_dir.iterdir()):
        if not d.is_dir():
            continue
        meta_path = d / "meta.json"
        journal_path = d / "journal.jsonl"
        if not meta_path.exists() or not journal_path.exists():
            continue
        try:
            meta = _json.loads(meta_path.read_text())
        except _json.JSONDecodeError:
            continue
        if meta.get("state") != "complete":
            continue
        if resume and d.name in done_ids:
            continue
        candidates.append(d)

    if not candidates:
        click.secho("No meetings to process", fg="yellow")
        return

    click.echo(f"Found {len(candidates)} meeting(s) to reprocess")

    if dry_run:
        for d in candidates:
            summary_path = d / "summary.json"
            status = "has summary" if summary_path.exists() else "no summary"
            click.echo(f"  {d.name} ({status})")
        click.echo(f"\nDry run: {len(candidates)} meetings would be processed")
        return

    succeeded = 0
    failed = 0
    failed_ids: list[str] = []

    for i, meeting_dir in enumerate(candidates, 1):
        meeting_id = meeting_dir.name
        summary_path = meeting_dir / "summary.json"
        backup_path = meeting_dir / "summary.v1.bak.json"

        click.echo(f"[{i}/{len(candidates)}] {meeting_id}: ", nl=False)

        try:
            # Backup existing summary
            if summary_path.exists() and not backup_path.exists():
                shutil.copy2(summary_path, backup_path)

            # Generate new summary (writes to summary.json internally)
            # We need to intercept and validate, so we generate to tmp first
            result = asyncio.run(
                generate_summary(
                    meeting_dir=meeting_dir,
                    vllm_url=vllm_url,
                )
            )

            if result.get("error"):
                click.secho(f"FAILED ({result['error']})", fg="red")
                failed += 1
                failed_ids.append(meeting_id)
                if backup_path.exists() and not summary_path.exists():
                    shutil.copy2(backup_path, summary_path)
                continue

            if not result.get("key_insights") or not result.get("named_entities"):
                click.secho("FAILED (missing v2 fields)", fg="red")
                failed += 1
                failed_ids.append(meeting_id)
                if backup_path.exists():
                    shutil.copy2(backup_path, summary_path)
                continue

            click.secho("OK", fg="green")
            succeeded += 1

            done_ids.add(meeting_id)
            state_path.write_text(
                _json.dumps(
                    {
                        "completed": sorted(done_ids),
                        "last_updated": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                    },
                    indent=2,
                )
                + "\n"
            )

        except Exception as e:
            click.secho(f"FAILED ({e})", fg="red")
            failed += 1
            failed_ids.append(meeting_id)
            if backup_path.exists() and summary_path.exists():
                # generate_summary already wrote; restore backup
                shutil.copy2(backup_path, summary_path)

    click.echo()
    click.secho(
        f"Done: {succeeded} succeeded, {failed} failed", fg="green" if failed == 0 else "yellow"
    )
    if failed_ids:
        click.echo("Failed meetings:")
        for mid in failed_ids:
            click.echo(f"  {mid}")


# ─────────────────────────────────────────────────────────────────────
# Per-meeting glossary + attendee roster sidecars (Phase 1 of the JA↔EN
# translation-quality plan). Stored as independent sidecar files NOT in
# MeetingMeta - see storage.py:_atomic_write_json + neighbours for the
# atomic write-rename pattern. The live ASR system prompt + (later) the
# live translation prompt read these for contextual biasing.
# ─────────────────────────────────────────────────────────────────────
