"""`app.client_address.client_ip`: whose X-Forwarded-For is believed (RFC 0012)."""
import logging
import re
from pathlib import Path

import pytest
from starlette.requests import Request

from app import client_address
from app.client_address import client_ip

ROOT = Path(__file__).resolve().parent.parent
LOGGER = "app.client_address"


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch):
    # The one-time warnings are per process; every test starts without them.
    monkeypatch.setattr(client_address, "_warned", set())


def _request(peer: str | None, *forwarded: str) -> Request:
    """A request from `peer`, one X-Forwarded-For line per `forwarded` value."""
    scope = {"type": "http", "headers": [(b"x-forwarded-for", v.encode("latin-1")) for v in forwarded]}
    if peer is not None:
        scope["client"] = (peer, 1234)
    return Request(scope)


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


def test_default_trusts_a_proxy_on_a_private_network():
    assert client_ip(_request("10.0.1.5", "203.0.113.7")) == "203.0.113.7"


def test_v5_0_0_4_1_3_forged_header_from_untrusted_peer_does_not_change_the_key(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    assert client_ip(_request("198.51.100.20", "192.0.2.99")) == "198.51.100.20"
    assert client_ip(_request("198.51.100.20", "192.0.2.98")) == "198.51.100.20"
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].startswith("Ignoring X-Forwarded-For from 198.51.100.20")


def test_v5_0_0_4_1_3_right_most_untrusted_entry_wins(override_settings):
    override_settings(trusted_proxies="10.0.1.5")
    assert client_ip(_request("10.0.1.5", "192.0.2.99, 203.0.113.7")) == "203.0.113.7"


@pytest.mark.parametrize("value", [
    "client-abc",
    "203.0.113.7:443",
    "[2001:db8::1]",
    "203.0.113.7,,10.0.0.1",
    "203.0.113.7\x1b[31m",
])
def test_v5_0_0_2_2_1_malformed_header_falls_back_to_peer(caplog, value):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    assert client_ip(_request("10.0.1.5", value)) == "10.0.1.5"
    assert client_ip(_request("10.0.1.5", value)) == "10.0.1.5"
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "not an IP address" in warnings[0]
    assert value not in warnings[0] and "client-abc" not in warnings[0]


def test_v5_0_0_2_2_1_empty_header_gives_the_peer_without_a_warning(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    assert client_ip(_request("10.0.1.5", "")) == "10.0.1.5"
    assert client_ip(_request("198.51.100.20", "")) == "198.51.100.20"
    assert _warnings(caplog) == []


def test_multiple_proxies_and_header_lines(override_settings):
    override_settings(trusted_proxies="10.0.0.0/8")
    assert client_ip(_request("10.0.0.3", "203.0.113.7, 10.0.0.2")) == "203.0.113.7"
    assert client_ip(_request("10.0.0.3", "203.0.113.7", "10.0.0.2")) == "203.0.113.7"
    # The right-most untrusted entry wins across lines too.
    assert client_ip(_request("10.0.0.3", "192.0.2.99", "203.0.113.7, 10.0.0.2")) == "203.0.113.7"


def test_all_trusted_uses_left_most_and_none_trusts_nobody(override_settings, caplog):
    assert client_ip(_request("10.0.1.5", "192.168.1.20")) == "192.168.1.20"
    assert client_ip(_request("10.0.1.5", "192.168.1.20, 10.0.0.9")) == "192.168.1.20"
    override_settings(trusted_proxies="none")
    caplog.set_level(logging.WARNING, logger=LOGGER)
    assert client_ip(_request("10.0.1.5", "192.168.1.20")) == "10.0.1.5"
    assert client_ip(_request("127.0.0.1", "203.0.113.7")) == "127.0.0.1"
    assert len(_warnings(caplog)) == 1


def test_address_normalisation_and_non_ip_peers():
    assert client_ip(_request("::ffff:10.0.1.5", "::ffff:203.0.113.7")) == "203.0.113.7"
    assert client_ip(_request("::ffff:198.51.100.20")) == "198.51.100.20"
    assert client_ip(_request("2001:DB8::1")) == "2001:db8::1"
    assert client_ip(_request(None, "203.0.113.7")) == "unknown"
    assert client_ip(_request("testclient", "203.0.113.7")) == "testclient"


def test_uvicorn_proxy_headers_are_off():
    # One mechanism derives the client address: the app's, not uvicorn's.
    cmd = [line for line in (ROOT / "Dockerfile").read_text().splitlines() if line.startswith("CMD ")]
    assert len(cmd) == 1 and '"--no-proxy-headers"' in cmd[0]
    makefile = (ROOT / "Makefile").read_text()
    dev = re.search(r"^dev:.*?(?=^\S)", makefile, re.M | re.S)
    assert dev and "uvicorn" in dev.group(0) and "--no-proxy-headers" in dev.group(0)
