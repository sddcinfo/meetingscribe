# Translation-quality eval - privacy posture

The eval harness at `scripts/eval/judge_translation.py` scores
translation quality against frozen baselines as part of the JA↔EN
translation-quality plan.
Meeting transcripts contain customer / partner names, account details,
and internal product references. This document is the contract for what
leaves the GB10.

## Default posture: local-only

Two judges run by default, both fully on-box:

- **COMET-Kiwi 22** (`Unbabel/wmt22-cometkiwi-da`) - local pip dep,
  ~1.2 GB model cached under HuggingFace. No network egress at score
  time after the initial cache fetch.
- **Qwen3.6-35B local** via the autosre vLLM on `:8010` - already used
  for production live + summary translation. Same on-box endpoint;
  no new egress.

With these two alone, raw transcripts never leave the GB10.

## External judges are strictly opt-in

Claude Opus 4.7 (Anthropic API) and Codex GPT-5.5 (OpenAI API) are
gated on **both** of these being true:

1. `--allow-external-judges` is passed to the `score` subcommand.
2. The env var `SCRIBE_EXTERNAL_JUDGING_CONSENT=<meeting_id>` exactly
   matches the run's `--meeting-id`. A stray flag without the matching
   env value refuses to send anything.

This belt-and-braces design defeats every "I forgot the flag" foot-gun
that's bitten similar review pipelines in the past.

## Redaction before any external send

When the consent gate opens, every (source, candidate) pair passes
through `build_redactor()` first:

- **Attendees** from `meetings/<id>/attendees.json` get pseudonymised
  as `PERSON_1`, `PERSON_2`, … by exact-match string replace.
- **Glossary keys** from `meetings/<id>/glossary.json` get
  pseudonymised as `TERM_1`, `TERM_2`, ….
- **Numeric IDs ≥ 4 digits** are replaced with `NUM`.
- **Surrounding-context** (`CONTEXT_BEFORE` / `CONTEXT_AFTER`) is
  REPLACED with the literal string `(redacted)` - not even redacted
  context leaves the box, because context can include yet-unredacted
  surface forms.

The mapping table stays local in the score run's memory. Only its
sha256 is recorded in the manifest (`redaction_table_sha256`) for
traceability - there's no way to reverse the redaction from what
leaves the box, but a future operator with the same attendees +
glossary on disk can reproduce the exact mapping.

## Retention

- `eval-out/` is in `.gitignore`.
- External-judge artifacts (`opus.jsonl`, `codex.jsonl`) contain
  scores keyed by segment_id, plus the rubric judge's free-form
  `notes` field. They do **not** contain the raw transcript text.
- `summary.json` aggregates only - no per-segment text.
- A 30-day local-retention sweep removes old `eval-out/<meeting>/<tag>/`
  directories from `scripts/ci_local.py` (Phase 0.7).

## Operator workflow

```bash
# Default local-only (recommended)
python scripts/eval/judge_translation.py score \
    --journal meetings/ee0498cc-.../journal.jsonl \
    --meeting-id ee0498cc-... \
    --tag baseline-production

# Opt in to external judges (requires the consent env to MATCH the id)
SCRIBE_EXTERNAL_JUDGING_CONSENT=ee0498cc-... \
ANTHROPIC_API_KEY=... \
OPENAI_API_KEY=... \
python scripts/eval/judge_translation.py score \
    --journal meetings/ee0498cc-.../journal.jsonl \
    --meeting-id ee0498cc-... \
    --tag baseline-production-with-external \
    --glossary-file meetings/ee0498cc-.../glossary.json \
    --attendees-file meetings/ee0498cc-.../attendees.json \
    --allow-external-judges
```

The script logs to stderr exactly which judges ran, whether redaction
was applied, and the redaction-table sha for the run's audit trail.
