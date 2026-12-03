# Network hardening for user bot processes on this host:
# 1) Force IPv4: the host's IPv6 egress is unreliable for some clients.
# 2) Enable aggressive TCP keepalive on every socket: the host's egress NAT
#    kills connections that stay silent ~60s (Telegram long-polls are silent
#    while held), which reset/ghosted urllib bots. Keepalive probes keep the
#    NAT mapping alive; harmless for short-lived connections.
import socket

_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, socktype=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, socktype, proto,
                             flags)


socket.getaddrinfo = _ipv4_getaddrinfo

_real_socket = socket.socket


class _KeepaliveSocket(_real_socket):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            self.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
            self.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            self.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass


socket.socket = _KeepaliveSocket
