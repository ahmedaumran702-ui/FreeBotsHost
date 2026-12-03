# Force IPv4 for user bot processes: this host's IPv6 egress blackholes
# shortly after boot, and urllib's sequential address fallback then stalls
# ~60s per API call. httpx races families and is unaffected; urllib is not.
import socket

_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, socktype=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, socktype, proto,
                             flags)


socket.getaddrinfo = _ipv4_getaddrinfo
