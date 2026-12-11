"""Preflight: refuse to start when the published ports could be reachable from the internet.

Run once before every other service by the compose `preflight` service, in the host's network
namespace so it can read the host's interface addresses. It checks the configuration, not the
network: a private address can still be forwarded from the internet by a router or firewall, and
Docker-published ports bypass host firewalls such as ufw.
"""
import ipaddress
import os
import sys

from .logging import setup_logging

LOGGER = setup_logging(__name__)

BIND_VAR = 'WIS2DOWNLOADER_BIND_ADDRESS'
ALLOW_ALL_VAR = 'WIS2DOWNLOADER_ALLOW_ALL_INTERFACES'

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_host_addresses(fib_trie: str, if_inet6: str) -> set[Address]:
    """Local addresses from /proc/net/fib_trie (IPv4) and /proc/net/if_inet6 (IPv6)."""
    addresses: set[Address] = set()
    last = None
    for line in fib_trie.splitlines():
        text = line.strip()
        if text.startswith('|--'):
            last = text[3:].strip()
        elif text == '/32 host LOCAL' and last:
            addresses.add(ipaddress.IPv4Address(last))
    for line in if_inet6.splitlines():
        fields = line.split()
        if fields and len(fields[0]) == 32:
            addresses.add(ipaddress.IPv6Address(int(fields[0], 16)))
    return addresses


def read_host_addresses() -> set[Address] | None:
    """The host's interface addresses, or None if they cannot be read."""
    try:
        with open('/proc/net/fib_trie') as v4:
            fib_trie = v4.read()
        try:
            with open('/proc/net/if_inet6') as v6:
                if_inet6 = v6.read()
        except FileNotFoundError:  # IPv6 disabled
            if_inet6 = ''
        return parse_host_addresses(fib_trie, if_inet6)
    except (OSError, ValueError) as e:
        LOGGER.error("Could not read the host's interface addresses: %s", e)
        return None


def check(bind: str, allow_all: bool, host_addresses: set[Address] | None) -> str | None:
    """Return why *bind* could expose the published ports, or None if it is safe."""
    try:
        address = ipaddress.ip_address(bind.strip('[]'))
    except ValueError:
        return f"{BIND_VAR}={bind!r} is not an IP address"
    if address.is_unspecified:
        if not allow_all:
            return (f"{BIND_VAR}={bind} publishes the ports on every host interface. Use 127.0.0.1 or one of "
                    f"this host's private addresses, or set {ALLOW_ALL_VAR}=true if the host is only on an "
                    f"internal network")
        if host_addresses is None:
            return f"{BIND_VAR}={bind}: the host's interfaces could not be checked for public addresses"
        # 0.0.0.0 publishes on IPv4 interfaces; :: on all
        public = sorted(str(a) for a in host_addresses
                        if a.is_global and (address.version == 6 or a.version == 4))
        if public:
            return (f"{BIND_VAR}={bind} would publish the ports on this host's public address(es) "
                    f"{', '.join(public)}. Use 127.0.0.1 or one of this host's private addresses")
        return None
    if address.is_global:
        return (f"{BIND_VAR}={bind} is a public address. Use 127.0.0.1 or one of this host's private "
                f"addresses: the downloader must not be reachable from the internet")
    return None


def main() -> int:
    bind = os.getenv(BIND_VAR) or '127.0.0.1'
    allow_all = os.getenv(ALLOW_ALL_VAR, 'false').strip().lower()
    if allow_all not in ('true', 'false'):
        LOGGER.error("%s must be true or false, got %r", ALLOW_ALL_VAR, allow_all)
        return 1
    try:
        all_interfaces = ipaddress.ip_address(bind.strip('[]')).is_unspecified
    except ValueError:
        all_interfaces = False  # check() reports it
    error = check(bind, allow_all == 'true', read_host_addresses() if all_interfaces else set())
    if error:
        LOGGER.error("Refusing to start: %s", error)
        return 1
    LOGGER.info("Published ports bound to %s", bind)
    return 0


if __name__ == '__main__':
    sys.exit(main())
