import ipaddress

import pytest

from shared import preflight

FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
     |-- 192.168.1.0
        /24 link UNICAST
     |-- 192.168.1.20
        /32 host LOCAL
     |-- 203.0.113.7
        /32 link UNICAST
     |-- 8.8.4.4
        /32 host LOCAL
"""
IF_INET6 = """00000000000000000000000000000001 01 80 10 80       lo
fe800000000000000000000000000001 02 40 20 80     eth0
20014860486000000000000000008888 02 40 00 00     eth0
"""

PRIVATE = {ipaddress.ip_address(a) for a in ("127.0.0.1", "192.168.1.20", "fe80::1")}
PUBLIC_V4 = PRIVATE | {ipaddress.ip_address("8.8.4.4")}
PUBLIC_V6 = PRIVATE | {ipaddress.ip_address("2001:4860:4860::8888")}


def test_parse_host_addresses():
    assert preflight.parse_host_addresses(FIB_TRIE, IF_INET6) == {
        ipaddress.ip_address(a) for a in
        ("127.0.0.1", "192.168.1.20", "8.8.4.4", "::1", "fe80::1", "2001:4860:4860::8888")}


@pytest.mark.parametrize("bind", ["127.0.0.1", "10.1.2.3", "172.16.0.5", "192.168.1.20", "fd00::5", "[fd00::5]",
                                  "::1", "100.64.1.1"])
def test_internal_addresses_allowed(bind):
    assert preflight.check(bind, False, False, set()) == (None, None)


@pytest.mark.parametrize("bind", ["8.8.8.8", "2001:4860:4860::8888"])
def test_public_refused_without_override(bind):
    error, _ = preflight.check(bind, True, False, PRIVATE)

    assert preflight.ALLOW_PUBLIC_VAR in error


@pytest.mark.parametrize("bind", ["8.8.8.8", "2001:4860:4860::8888"])
def test_public_allowed_with_override_and_warns(bind):
    error, warning = preflight.check(bind, False, True, PRIVATE)

    assert error is None
    assert bind in warning


@pytest.mark.parametrize("bind", ["myhost", "localhost", ""])
def test_not_an_ip_refused(bind):
    error, _ = preflight.check(bind, True, True, set())

    assert "not an IP address" in error


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "[::]", "0:0:0:0:0:0:0:0"])
def test_all_interfaces_refused_without_override(bind):
    error, _ = preflight.check(bind, False, True, PRIVATE)

    assert preflight.ALLOW_ALL_VAR in error


def test_all_interfaces_allowed_with_override_on_internal_host():
    assert preflight.check("0.0.0.0", True, False, PRIVATE) == (None, None)


def test_all_interfaces_refused_with_override_on_host_with_public_address():
    error, _ = preflight.check("0.0.0.0", True, False, PUBLIC_V4)

    assert "8.8.4.4" in error
    assert preflight.ALLOW_PUBLIC_VAR in error


def test_all_interfaces_on_host_with_public_address_needs_both_overrides():
    error, warning = preflight.check("0.0.0.0", True, True, PUBLIC_V4)

    assert error is None
    assert "8.8.4.4" in warning


def test_ipv4_bind_ignores_public_ipv6():
    # 0.0.0.0 publishes on IPv4 only
    assert preflight.check("0.0.0.0", True, False, PUBLIC_V6) == (None, None)
    assert "2001:4860:4860::8888" in preflight.check("::", True, False, PUBLIC_V6)[0]


def test_all_interfaces_fails_closed_when_interfaces_unreadable():
    assert "could not be checked" in preflight.check("0.0.0.0", True, True, None)[0]


@pytest.mark.parametrize("env, expected", [
    ({}, 0),
    ({"WIS2DOWNLOADER_BIND_ADDRESS": "192.168.1.20"}, 0),
    ({"WIS2DOWNLOADER_BIND_ADDRESS": "0.0.0.0"}, 1),
    ({"WIS2DOWNLOADER_BIND_ADDRESS": "8.8.8.8"}, 1),
    ({"WIS2DOWNLOADER_BIND_ADDRESS": "8.8.8.8", "WIS2DOWNLOADER_ALLOW_PUBLIC_ADDRESS": "true"}, 0),
    ({"WIS2DOWNLOADER_ALLOW_PUBLIC_ADDRESS": "1"}, 1),
    ({"WIS2DOWNLOADER_ALLOW_ALL_INTERFACES": "yes"}, 1),
])
def test_main(monkeypatch, env, expected):
    for name in (preflight.BIND_VAR, preflight.ALLOW_ALL_VAR, preflight.ALLOW_PUBLIC_VAR):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert preflight.main() == expected


def test_main_reads_interfaces_for_all_interfaces(monkeypatch):
    monkeypatch.setenv(preflight.BIND_VAR, "0.0.0.0")
    monkeypatch.setenv(preflight.ALLOW_ALL_VAR, "true")
    monkeypatch.setattr(preflight, "read_host_addresses", lambda: PUBLIC_V4)

    assert preflight.main() == 1
