"""The guest PIN endpoint is brute-force throttled per source IP.

A 4-digit PIN (10k combinations) guards the live transcript view on an open OWE
AP, so an unthrottled endpoint is seconds of guessing. These cover the sliding
window in routes/guest_auth.py: allowed up to the cap, refused past it, healed
once the window ages out, and per-IP isolated.
"""

from __future__ import annotations

import time

import pytest

from meeting_scribe.routes import guest_auth


@pytest.fixture(autouse=True)
def _clear_fails():
    guest_auth._pin_fails.clear()
    yield
    guest_auth._pin_fails.clear()


def test_allows_up_to_the_cap_then_refuses():
    ip = "10.42.0.50"
    # Below the cap: every check returns 0 (allowed).
    for _ in range(guest_auth._PIN_MAX_FAILS):
        assert guest_auth._pin_retry_after(ip) == 0
        guest_auth._pin_fails.setdefault(ip, []).append(time.monotonic())
    # The (MAX+1)th attempt is locked out with a positive retry-after.
    assert guest_auth._pin_retry_after(ip) > 0


def test_window_ages_out_and_heals():
    ip = "10.42.0.51"
    old = time.monotonic() - (guest_auth._PIN_WINDOW_S + 1)
    guest_auth._pin_fails[ip] = [old] * guest_auth._PIN_MAX_FAILS
    # All failures are older than the window: pruned, caller allowed again.
    assert guest_auth._pin_retry_after(ip) == 0
    assert ip not in guest_auth._pin_fails  # stale entry dropped, no leak


def test_throttle_is_per_ip():
    a, b = "10.42.0.52", "10.42.0.53"
    guest_auth._pin_fails[a] = [time.monotonic()] * guest_auth._PIN_MAX_FAILS
    assert guest_auth._pin_retry_after(a) > 0  # a is locked
    assert guest_auth._pin_retry_after(b) == 0  # b is unaffected
