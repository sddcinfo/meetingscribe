"""Tests for the opt-in, profile-scoped Dell post-ASR corrections."""

from __future__ import annotations

from meeting_scribe import dell_corrections
from meeting_scribe.dell_corrections import correct_text, profile_active


def test_corrects_when_profile_active():
    assert correct_text("we deploy power stone here", active=True) == "we deploy PowerStore here"
    assert correct_text("パワーストを買った", active=True).startswith("PowerStore")


def test_noop_when_profile_inactive():
    # The same text is left untouched when the Dell profile is off: "Nasu" is a
    # legitimate place/surname, so we never correct it globally.
    assert (
        correct_text("I visited Nasu last spring.", active=False) == "I visited Nasu last spring."
    )
    assert correct_text("we deploy power stone here", active=False) == "we deploy power stone here"


def test_nasu_corrected_only_inside_dell_profile():
    assert correct_text("the Nasu protocol", active=True) == "the NAS protocol"
    assert correct_text("the Nasu protocol", active=False) == "the Nasu protocol"


def test_whole_word_latin_matching():
    # must not corrupt a word that merely contains a key substring
    assert correct_text("Nasus is a champion", active=True) == "Nasus is a champion"


def test_profile_active_on_by_default(monkeypatch):
    # ON by default: no env, no meta -> active.
    monkeypatch.delenv("SCRIBE_DELL_GLOSSARY", raising=False)
    assert profile_active() is True
    assert profile_active({"glossary_profile": "dell"}) is True
    assert profile_active({}) is True
    # Per-meeting opt-out.
    assert profile_active({"glossary_profile": "off"}) is False
    assert profile_active({"glossary_profile": "none"}) is False
    # Global opt-out via the env knob.
    monkeypatch.setenv("SCRIBE_DELL_GLOSSARY", "0")
    assert profile_active() is False
    monkeypatch.setenv("SCRIBE_DELL_GLOSSARY", "1")
    assert profile_active() is True


def test_corrections_map_excludes_comment():
    from meeting_scribe import content_data

    corr = content_data.load_dell_corrections()
    assert all(not k.startswith("_") for k in corr)
    assert corr.get("power stone") == "PowerStore"
    assert dell_corrections  # module import smoke
