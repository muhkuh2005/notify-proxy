"""Telegram verification codes (app.services.verification).

Codes are created, looked up, expired and removed only through the module's
public functions. The clock is the public ``now_utc`` seam; it starts far in the
future so codes left over by other test files are already expired and swept on
the first lookup. Destination ids are negative so they never collide with real
rows created elsewhere, and every code a test creates is removed afterwards.
"""
from datetime import UTC, datetime, timedelta

import pytest

from app.services import verification


@pytest.fixture
def clock(monkeypatch):
    state = {"now": datetime(2100, 1, 1, 12, 0, tzinfo=UTC)}
    monkeypatch.setattr(verification, "now_utc", lambda: state["now"])
    yield state
    for dest_id in range(-10, 0):
        while (hit := verification.get_by_dest(dest_id)) is not None:
            verification.remove(hit[0])


@pytest.mark.parametrize("token, expected", [("123:abc", True), ("", False)])
def test_is_configured_follows_the_bot_token(override_settings, token, expected):
    override_settings(verification_bot_token=token)
    assert verification.is_configured() is expected


def test_create_returns_hex_code_valid_for_ten_minutes(clock):
    code = verification.create(-5, "@alice")
    assert len(code) == 6 and code == code.upper()
    int(code, 16)  # hex code
    assert verification.get_by_dest(-5) == (code, {
        "dest_id": -5,
        "label": "@alice",
        "expires": clock["now"] + timedelta(minutes=10),
    })


def test_get_by_dest_finds_the_matching_destination(clock):
    c1 = verification.create(-1, "one")
    c2 = verification.create(-2, "two")
    assert verification.get_by_dest(-2)[0] == c2
    assert verification.get_by_dest(-1)[0] == c1
    assert verification.get_by_dest(-3) is None


def test_expired_code_is_no_longer_found(clock):
    verification.create(-1, "old")
    clock["now"] += timedelta(minutes=5)
    fresh = verification.create(-2, "fresh")
    clock["now"] += timedelta(minutes=5, seconds=1)  # the first code is now past its expiry
    assert verification.get_by_dest(-1) is None
    assert verification.get_by_dest(-2)[0] == fresh


def test_code_is_still_valid_at_its_exact_expiry(clock):
    verification.create(-1, "x")
    clock["now"] += timedelta(minutes=10)  # expires == now, not < now
    assert verification.get_by_dest(-1) is not None


def test_remove_is_idempotent(clock):
    code = verification.create(-1, "x")
    verification.remove(code)
    assert verification.get_by_dest(-1) is None
    verification.remove(code)  # unknown code: no error
    verification.remove("NOPE00")
