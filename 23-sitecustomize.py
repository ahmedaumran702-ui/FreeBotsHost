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


# ---------------------------------------------------------------- activity counter
# How many people use a hosted bot? The host never sees a user bot's updates, so
# this counter is injected into the user's own process by sitecustomize and
# wraps json.loads: every getUpdates reply is a JSON object whose result is a
# list of updates, so counting there covers python-telegram-bot, pyTelegramBotAPI,
# aiogram and raw urllib/requests bots alike. It stores counts and numeric chat
# ids only - never names or usernames - writes to the file the runner points at,
# and always returns the untouched value, so the bot behaves exactly as before.
import json as _cjson
import os as _cos
import threading as _cthreading
import time as _ctime

_MAX_IDS = 20000
_MAX_DAY_IDS = 5000
_MAX_MONTH_IDS = 10000
_FLUSH_EVERY = 5.0

_cstate = None
_clock = _cthreading.Lock()
_cpath = None
_cdirty = False
_clast = 0.0

_CUPD_KEYS = ("message", "edited_message", "channel_post", "edited_channel_post",
              "callback_query", "inline_query", "chosen_inline_result",
              "pre_checkout_query", "shipping_query", "my_chat_member",
              "chat_member", "chat_join_request", "poll_answer")


def _cday():
    return _ctime.strftime("%Y-%m-%d")


def _cmonth():
    return _ctime.strftime("%Y-%m")


def _cflush():
    global _cdirty, _clast
    if not _cpath:
        return
    with _clock:
        try:
            tmp = _cpath + ".tmp"
            with open(tmp, "w") as fh:
                _cjson.dump(_cstate, fh)
            _cos.replace(tmp, _cpath)
            _cdirty = False
            _clast = _ctime.time()
        except Exception:
            pass


def _cbump(ids):
    global _cdirty
    day, month = _cday(), _cmonth()
    with _clock:
        if _cstate.get("day") != day:
            _cstate["day"] = day
            _cstate["day_ids"] = []
        if _cstate.get("month") != month:
            _cstate["month"] = month
            _cstate["month_ids"] = []
        seen = set(_cstate.get("ids") or [])
        dseen = set(_cstate.get("day_ids") or [])
        mseen = set(_cstate.get("month_ids") or [])
        for cid in ids:
            _cstate["msgs"] = int(_cstate.get("msgs") or 0) + 1
            if cid not in seen and len(seen) < _MAX_IDS:
                seen.add(cid)
            if cid not in dseen and len(dseen) < _MAX_DAY_IDS:
                dseen.add(cid)
            if cid not in mseen and len(mseen) < _MAX_MONTH_IDS:
                mseen.add(cid)
        _cstate["ids"] = sorted(seen)
        _cstate["day_ids"] = sorted(dseen)
        _cstate["month_ids"] = sorted(mseen)
        _cdirty = True


def _cids(updates):
    out = []
    for up in updates:
        if not isinstance(up, dict):
            continue
        for key in _CUPD_KEYS:
            obj = up.get(key)
            if not isinstance(obj, dict):
                continue
            src = obj.get("from")
            if not isinstance(src, dict):
                src = obj.get("chat")
            if not isinstance(src, dict):
                continue
            cid = src.get("id")
            try:
                cid = int(cid)
            except (TypeError, ValueError):
                cid = None
            if cid is not None:
                out.append(cid)
            break
    return out


def _cinstall(path):
    global _cstate, _cpath
    _cpath = path
    _cstate = {}
    try:
        with open(path, "r") as fh:
            loaded = _cjson.load(fh)
        if isinstance(loaded, dict):
            _cstate = loaded
    except Exception:
        pass
    _cstate.setdefault("ids", [])
    _cstate.setdefault("day_ids", [])
    _cstate.setdefault("month_ids", [])
    _cstate.setdefault("msgs", 0)
    _cstate.setdefault("day", _cday())
    _cstate.setdefault("month", _cmonth())

    original = _cjson.loads

    def loads(s, *args, **kwargs):
        data = original(s, *args, **kwargs)
        try:
            if (isinstance(data, dict) and data.get("ok") is True
                    and isinstance(data.get("result"), list)):
                ups = data["result"]
                if ups and isinstance(ups[0], dict) and "update_id" in ups[0]:
                    ids = _cids(ups)
                    if ids:
                        _cbump(ids)
                        if _cdirty and _ctime.time() - _clast > _FLUSH_EVERY:
                            _cflush()
        except Exception:
            pass
        return data

    _cjson.loads = loads
    try:
        import atexit
        atexit.register(_cflush)
    except Exception:
        pass


if _cos.environ.get("HOSTBOT_COUNT_FILE"):
    try:
        _cinstall(_cos.environ["HOSTBOT_COUNT_FILE"])
    except Exception:
        pass
