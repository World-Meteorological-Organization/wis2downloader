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
ALLOW_PUBLIC_VAR = 'WIS2DOWNLOADER_ALLOW_PUBLIC_ADDRESS'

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


def check(bind: str, allow_all: bool, allow_public: bool,
          host_addresses: set[Address] | None) -> tuple[str | None, str | None]:
    """Return (error, warning) for *bind*: error if it could expose the published ports."""
    try:
        address = ipaddress.ip_address(bind.strip('[]'))
    except ValueError:
        return f"{BIND_VAR}={bind!r} is not an IP address", None
    if address.is_unspecified:
        if not allow_all:
            return (f"{BIND_VAR}={bind} publishes the ports on every host interface. Use 127.0.0.1 or one of "
                    f"this host's private addresses, or set {ALLOW_ALL_VAR}=true if the host is only on an "
                    f"internal network"), None
        if host_addresses is None:
            return f"{BIND_VAR}={bind}: the host's interfaces could not be checked for public addresses", None
        # 0.0.0.0 publishes on IPv4 interfaces; :: on all
        public = sorted(str(a) for a in host_addresses
                        if a.is_global and (address.version == 6 or a.version == 4))
        if not public:
            return None, None
        where = f"this host's public address(es) {', '.join(public)}"
    elif address.is_global:
        where = f"the public address {bind}"
    else:
        return None, None
    if not allow_public:
        return (f"{BIND_VAR}={bind} would publish the ports on {where}. Use 127.0.0.1 or one of this host's "
                f"private addresses, or set {ALLOW_PUBLIC_VAR}=true if that address is only reachable from an "
                f"internal network"), None
    return None, (f"{ALLOW_PUBLIC_VAR}=true: publishing the ports on {where}. Make sure it is not reachable "
                  f"from the internet")


def _flag(name: str) -> bool | None:
    value = os.getenv(name, 'false').strip().lower()
    if value not in ('true', 'false'):
        LOGGER.error("%s must be true or false, got %r", name, value)
        return None
    return value == 'true'


def main() -> int:
    bind = os.getenv(BIND_VAR) or '127.0.0.1'
    allow_all, allow_public = _flag(ALLOW_ALL_VAR), _flag(ALLOW_PUBLIC_VAR)
    if allow_all is None or allow_public is None:
        return 1
    try:
        all_interfaces = ipaddress.ip_address(bind.strip('[]')).is_unspecified
    except ValueError:
        all_interfaces = False  # check() reports it
    error, warning = check(bind, allow_all, allow_public, read_host_addresses() if all_interfaces else set())
    if error:
        LOGGER.error("Refusing to start: %s", error)
        return 1
    if warning:
        LOGGER.warning(warning)
    LOGGER.info("Published ports bound to %s", bind)
    return 0


if __name__ == '__main__':
    sys.exit(main())
