"""Website login for UltraHost: Telegram code -> site session.

Flow: the site asks for a nonce, the user opens the login bot with that nonce,
the bot sends a 6-digit code, the user types it on the site, and the site gets
an httpOnly session cookie. The hosting bot only serves users who hold a live
session, so a login on the site is what unlocks the bot.

Codes live 10 minutes, work once, allow 5 tries, and sessions last 30 days.
Nothing here needs a key or a paid service.
"""
import json
import os
import secrets
import time

from aiohttp import web

import config

CODE_TTL = 600            # 10 minutes
CODE_TRIES = 5
SESSION_TTL = 30 * 86400  # 30 days
COOKIE = "uh_sess"
NONCE_COOKIE = "uh_nonce"

PENDING = {}              # nonce -> {code, exp, tries, uid, chat_id}


def _now():
    return int(time.time())


def new_nonce():
    nonce = secrets.token_hex(16)
    PENDING[nonce] = {"code": None, "exp": _now() + CODE_TTL, "tries": 0,
                      "uid": None, "chat_id": None}
    return nonce


def _prune():
    now = _now()
    for k in [k for k, v in PENDING.items() if v["exp"] < now - 3600]:
        PENDING.pop(k, None)


def attach_code(nonce, uid, chat_id):
    """Called by the login bot: bind a fresh 6-digit code to this nonce."""
    _prune()
    rec = PENDING.get(nonce)
    if not rec or rec["exp"] < _now():
        return None
    code = "%06d" % secrets.randbelow(1000000)
    rec.update({"code": code, "uid": int(uid), "chat_id": int(chat_id),
                "exp": _now() + CODE_TTL, "tries": 0})
    return code


def norm_code(code):
    """Digits only, Arabic-Indic and Persian digits folded to 0-9."""
    s = str(code or "").strip()
    table = {}
    for i, ch in enumerate("\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"):
        table[ord(ch)] = str(i)
    for i, ch in enumerate("\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"):
        table[ord(ch)] = str(i)
    s = s.translate(table)
    return "".join(ch for ch in s if ch.isdigit())


def _sessions(db):
    return db.state.setdefault("sessions", {})


def verify(db, nonce, code):
    """Check a code and mint a session. Returns (token, uid, error)."""
    _prune()
    rec = PENDING.get(nonce)
    if not rec or not rec.get("code"):
        return None, None, "اطلب كودًا جديدًا من الموقع."
    if rec["exp"] < _now():
        PENDING.pop(nonce, None)
        return None, None, "انتهت صلاحية الكود. اطلب كودًا جديدًا."
    rec["tries"] += 1
    if rec["tries"] > CODE_TRIES:
        PENDING.pop(nonce, None)
        return None, None, "محاولات كثيرة. اطلب كودًا جديدًا."
    if norm_code(code) != rec["code"]:
        return None, None, "الكود غير صحيح."
    uid = rec["uid"]
    PENDING.pop(nonce, None)
    token = secrets.token_hex(24)
    sess = _sessions(db)
    sess[token] = {"uid": uid, "until": _now() + SESSION_TTL}
    for t in [t for t, s in sess.items() if s.get("until", 0) < _now()]:
        sess.pop(t, None)
    db.mark()
    return token, uid, None


def logged_in(db, uid):
    """True when this Telegram id holds a live site session."""
    now = _now()
    for s in _sessions(db).values():
        if s.get("uid") == int(uid) and s.get("until", 0) > now:
            return True
    return False


def revoke_uid(db, uid):
    sess = _sessions(db)
    for t in [t for t, s in sess.items() if s.get("uid") == int(uid)]:
        sess.pop(t, None)
    db.mark()


SITE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site")


def add_routes(app, db, login_bot, site_dir=None):
    """Mount the site and its login endpoints on the bot's web app."""
    root = site_dir or SITE_DIR

    async def index(request):
        public = getattr(config, "SITE_PUBLIC_URL", "")
        if public and public.rstrip("/") not in str(request.url):
            raise web.HTTPFound(public)
        path = os.path.join(root, "index.html")
        if not os.path.isfile(path):
            return web.Response(status=404, text="site not found")
        with open(path, "r", encoding="utf-8") as fh:
            return web.Response(text=fh.read(), content_type="text/html")

    async def start(request):
        nonce = new_nonce()
        resp = web.json_response(
            {"nonce": nonce,
             "link": "https://t.me/%s?start=%s" % (login_bot, nonce)})
        resp.set_cookie(NONCE_COOKIE, nonce, max_age=CODE_TTL, httponly=True,
                        samesite="Lax", secure=True, path="/")
        return resp

    async def verify_view(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        nonce = (body.get("nonce") or "").strip() or \
            (request.cookies.get(NONCE_COOKIE) or "")
        token, uid, err = verify(db, nonce, body.get("code") or "")
        if err:
            return web.json_response({"ok": False, "error": err}, status=400)
        resp = web.json_response({"ok": True})
        resp.del_cookie(NONCE_COOKIE, path="/")
        resp.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True,
                        samesite="Lax", secure=True, path="/")
        return resp

    async def me(request):
        token = request.cookies.get(COOKIE)
        s = _sessions(db).get(token or "")
        if not s or s.get("until", 0) < _now():
            return web.json_response({"ok": False}, status=401)
        return web.json_response({"ok": True, "uid": s["uid"]})

    app.router.add_get("/", index)
    app.router.add_post("/auth/start", start)
    app.router.add_post("/auth/verify", verify_view)
    app.router.add_get("/auth/me", me)
    return app
