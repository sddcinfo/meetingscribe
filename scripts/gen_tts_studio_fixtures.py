"""Generate the pinned tts_studio fixture set for the TTS quality bench.

Writes one {voice, text} json per sample under
<fixture-dir>/tts_studio/<id>.json and appends the matching sha256-pinned
entries to benchmarks/fixtures/meeting_consolidation/MANIFEST.yaml.

The set is 10 EN (voice aiden) + 10 JA (voice ono_anna) meeting-style
sentences; the JA half embeds known pitch-accent homophone traps
(hashi bridge/chopsticks, ame rain/candy, kaki persimmon/oyster, the
kami trio) so a human MOS pass can hear accent errors, not just timbre.

Idempotent: existing sample files are left untouched unless --force, and
manifest entries are only appended for ids the manifest lacks.

Usage:
    python scripts/gen_tts_studio_fixtures.py [--fixture-dir DIR] [--force]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "benchmarks" / "fixtures" / "meeting_consolidation" / "MANIFEST.yaml"

# fields: id, language, voice, text, description
SAMPLES: list[tuple[str, str, str, str, str]] = [
    # English, meeting register (prod voice: aiden)
    (
        "tts_en_agenda",
        "en",
        "aiden",
        "Let's confirm the agenda for today's meeting before we begin.",
        "EN meeting opener",
    ),
    (
        "tts_en_revenue",
        "en",
        "aiden",
        "The quarterly revenue grew by roughly twenty percent year over year.",
        "EN numbers",
    ),
    (
        "tts_en_spec_deadline",
        "en",
        "aiden",
        "We need to finalize the specification by Friday to keep the launch on track.",
        "EN deadline",
    ),
    (
        "tts_en_timeline",
        "en",
        "aiden",
        "Could you walk us through the deployment timeline one more time?",
        "EN question intonation",
    ),
    (
        "tts_en_api_cache",
        "en",
        "aiden",
        "The API response time improved after we enabled the new cache layer.",
        "EN technical",
    ),
    (
        "tts_en_slides",
        "en",
        "aiden",
        "I will share the updated slides with everyone right after this call.",
        "EN commitment",
    ),
    (
        "tts_en_integration",
        "en",
        "aiden",
        "Please complete the integration tests before deploying to production.",
        "EN imperative",
    ),
    (
        "tts_en_onboarding",
        "en",
        "aiden",
        "We are seeing a drop-off in the onboarding flow around step three.",
        "EN analytics",
    ),
    (
        "tts_en_break",
        "en",
        "aiden",
        "Let's take a short break and reconvene in ten minutes.",
        "EN short utterance",
    ),
    (
        "tts_en_rollout",
        "en",
        "aiden",
        "To minimize the impact on customers, we will roll out region by region.",
        "EN long clause",
    ),
    # Japanese, meeting register with pitch-accent traps (prod voice: ono_anna)
    (
        "tts_ja_hashi",
        "ja",
        "ono_anna",
        "会議の前に橋を渡って、昼食には箸を使いました。",
        "JA pitch trap: hashi bridge vs chopsticks",
    ),
    (
        "tts_ja_ame",
        "ja",
        "ono_anna",
        "雨が降ってきたので、子供に飴をあげました。",
        "JA pitch trap: ame rain vs candy",
    ),
    (
        "tts_ja_ima",
        "ja",
        "ono_anna",
        "今の時点では、居間で待っていてください。",
        "JA pitch trap: ima now vs living room",
    ),
    (
        "tts_ja_kaki",
        "ja",
        "ono_anna",
        "秋になると柿がおいしくなりますが、海の牡蠣も人気です。",
        "JA pitch trap: kaki persimmon vs oyster",
    ),
    (
        "tts_ja_kami",
        "ja",
        "ono_anna",
        "神社の近くの紙の工場で、髪のサンプルを受け取りました。",
        "JA pitch trap: kami god/paper/hair",
    ),
    (
        "tts_ja_demo",
        "ja",
        "ono_anna",
        "来週の火曜日に、新しい製品のデモを予定しています。",
        "JA schedule",
    ),
    (
        "tts_ja_iken",
        "ja",
        "ono_anna",
        "この提案について、技術チームの意見を聞かせてください。",
        "JA request",
    ),
    (
        "tts_ja_uriage",
        "ja",
        "ono_anna",
        "売上は前年比で約二十パーセント増加しました。",
        "JA numbers",
    ),
    (
        "tts_ja_yusen",
        "ja",
        "ono_anna",
        "スケジュールの遅延を最小限に抑えるため、優先順位を見直しましょう。",
        "JA long clause",
    ),
    (
        "tts_ja_mokuhyo",
        "ja",
        "ono_anna",
        "次の四半期の目標について、明日の午前中に話し合いましょう。",
        "JA closer",
    ),
]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fixture-dir", type=Path, default=Path("/data/meeting-scribe-fixtures"))
    p.add_argument("--force", action="store_true", help="Rewrite existing sample json files.")
    args = p.parse_args()

    out_dir = args.fixture_dir / "tts_studio"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_text = MANIFEST.read_text()

    appended = 0
    for sample_id, lang, voice, text, desc in SAMPLES:
        path = out_dir / f"{sample_id}.json"
        if args.force or not path.exists():
            # sort_keys + no trailing whitespace so the sha256 is stable
            path.write_text(
                json.dumps({"voice": voice, "text": text}, ensure_ascii=False, sort_keys=True)
                + "\n"
            )
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if f"- id: {sample_id}\n" in manifest_text:
            continue
        manifest_text += (
            f"- id: {sample_id}\n"
            f"  kind: tts_studio\n"
            f"  language: {lang}\n"
            f"  sha256: {digest}\n"
            f'  description: "{desc}"\n'
        )
        appended += 1

    if appended:
        MANIFEST.write_text(manifest_text)
    print(f"{len(SAMPLES)} sample files ensured under {out_dir}; {appended} manifest entries added")
    return 0


if __name__ == "__main__":
    sys.exit(main())
