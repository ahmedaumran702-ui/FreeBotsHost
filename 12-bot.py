import asyncio
import os
import json
import re
import time

from aiohttp import web
from telegram import (BotCommand, BotCommandScopeChat, InlineKeyboardButton,
                      InlineKeyboardMarkup, Update)
from telegram.ext import (Application, ApplicationHandlerStop,
                          CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, TypeHandler, filters)

import auth
import callbacks
import cleanup
import loginbot
import name as botname
import sites
import config
import handlers_owner
import handlers_user
import util
from db import DB
from runner import Runner

DESC_SHORT = ("استضف بوتاتك ومواقعك: بايثون وPHP ومواقع HTML. "
              "خطة مجانية وخطة Pro.")
DESC_LONG = ("استضافة بوتات تليجرام ومواقع - خطة مجانية وخطة Pro:\n"
             "ارفع ملفات بايثون (.py) أو PHP (.php)، وبعد الفحص شغّلها ووقّفها "
             "وراجع سجلاتها من كلمة files.\n"
             "وأيضًا ارفع موقع جاهز (ملف zip يحتوي على index.html أو ملف HTML واحد) "
             "وستحصل على رابط يعمل مباشرة من كلمة sites.\n"
             "الخطة المجانية: 3 ملفات، كل ملف حتى 1 ميجا، وموقع واحد حتى 3 ميجا.\n"
             "خطة Pro: ملفات بلا حدود وحجم حتى 20 ميجا، و5 مواقع حتى 20 ميجا.")


def _net_diag():
    """One-shot network diagnosis at boot: measures raw urllib behaviour to
    Telegram from inside the container (new connection per call vs one
    persistent connection). Prints timings to the service logs."""
    import http.client
    import socket
    import time
    import urllib.request
    time.sleep(8)
    url = "https://api.telegram.org/"
    t0 = time.time()
    try:
        infos = socket.getaddrinfo("api.telegram.org", 443)
        addrs = sorted({i[4][0] for i in infos})
        print("[netdiag] dns %.2fs addrs=%s" % (time.time() - t0, addrs),
              flush=True)
    except Exception as e:
        print("[netdiag] dns FAIL %.1fs %r" % (time.time() - t0, e), flush=True)
    for i in range(4):
        t0 = time.time()
        try:
            with urllib.request.urlopen(url, timeout=70) as r:
                r.read(16)
            print("[netdiag] urlopen#%d ok %.1fs" % (i, time.time() - t0),
                  flush=True)
        except Exception as e:
            print("[netdiag] urlopen#%d FAIL %.1fs %r"
                  % (i, time.time() - t0, e), flush=True)
        time.sleep(1)
    try:
        t0 = time.time()
        conn = http.client.HTTPSConnection("api.telegram.org", 443,
                                           timeout=70)
        for i in range(4):
            t1 = time.time()
            conn.request("GET", "/")
            resp = conn.getresponse()
            resp.read(16)
            print("[netdiag] keepalive#%d ok %.1fs (conn open +%.1fs)"
                  % (i, time.time() - t1, time.time() - t0), flush=True)
            time.sleep(1)
        conn.close()
    except Exception as e:
        print("[netdiag] keepalive FAIL %r" % e, flush=True)
    print("[netdiag] done", flush=True)


# The words a user can type at any time, with the Arabic line that explains
# each one in Telegram's command list. Order = the order they are met.
WORD_COMMANDS = [
    ("menu", "القائمة الرئيسية"),
    ("upload", "رفع بوت أو موقع"),
    ("files", "ملفاتي"),
    ("sites", "مواقعي"),
    ("account", "حسابي"),
    ("invite", "رابط الدعوة"),
    ("gift", "الهدية اليومية"),
    ("pro", "الاشتراكات"),
    ("tips", "نصائح"),
    ("useful", "بوتات مفيدة"),
    ("channels", "قنوات مفيدة"),
]


async def refresh_commands(bot, owner):
    base = ([BotCommand("start", "تشغيل البوت")]
            + [BotCommand(w, d) for w, d in WORD_COMMANDS]
            + [BotCommand("about", "عن البوت")])
    await bot.set_my_commands(base)
    if owner:
        try:
            await bot.set_my_commands(
                base + [BotCommand("panel", "لوحة التحكم")],
                scope=BotCommandScopeChat(owner))
        except Exception as e:
            print("[bot] owner scope commands failed: %r" % e, flush=True)


async def cmd_claim(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db = ctx.bot_data["db"]
    if config.SETUP_SECRET and ctx.args and ctx.args[0] == config.SETUP_SECRET:
        db.state["owner"] = update.effective_user.id
        db.mark()
        await db.save(force=True)
        await refresh_commands(ctx.bot, update.effective_user.id)
        await update.message.reply_text("أنت الآن صاحب البوت.")
        await handlers_owner.show_panel(update.message, db)
    else:
        await update.message.reply_text("الرمز غير صحيح.")


async def _wh_proxy(request):
    """Forward Telegram webhook calls to a user's PHP bot running locally."""
    import aiohttp
    runner = request.app["runner"]
    uid = request.match_info["uid"]
    fname = request.match_info["fname"]
    secret = request.match_info["secret"]
    p = runner.procs.get(runner._key(uid, fname))
    if not p or not p.wh or not p.proc or p.proc.returncode is not None:
        return web.Response(status=503, text="bot not running")
    if secret != p.wh_secret:
        return web.Response(status=403, text="forbidden")
    body = await request.read()
    url = "http://127.0.0.1:%d/%s" % (p.wh_port, fname)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, data=body,
                              headers={"Content-Type": request.headers.get(
                                  "Content-Type", "application/json")},
                              timeout=aiohttp.ClientTimeout(total=20)) as r:
                out = await r.read()
                return web.Response(status=r.status, body=out)
    except Exception as e:
        print("[wh] proxy %s/%s failed: %r" % (uid, fname, e), flush=True)
        return web.Response(status=502, text="bot error")


async def _on_error(update, ctx):
    """Last line of defence: log the failure and always answer the user."""
    import traceback
    err = getattr(ctx, "error", None)
    print("[error] handler failed: %r" % err, flush=True)
    if err is not None:
        try:
            tb = "".join(traceback.format_exception(type(err), err,
                                                    err.__traceback__))
            print("[error] traceback:\n%s" % tb[-2000:], flush=True)
        except Exception:
            pass
    try:
        msg = getattr(update, "effective_message", None) if update else None
        if msg:
            await msg.reply_text("حصل خطأ غير متوقع، حاول مرة أخرى.")
    except Exception:
        pass


async def _site_serve(request):
    """Serve a user website: static from disk, PHP through its local server."""
    return await sites.serve(request, request.app["db"].state,
                             request.app["php_sites"])


async def _cf_selftest(app):
    """Prove the Cloudflare Pages pipeline once, at boot, from the log."""
    import cf
    await asyncio.sleep(8)
    try:
        res = await cf.selftest()
        print("[cf] selftest url=%s files=%s http=%s deleted=%s dep=%s"
              % (res["url"], res["files"], res["status"], res["deleted"],
                 res.get("dep")), flush=True)
    except Exception as e:
        print("[cf] selftest FAILED: %r" % e, flush=True)


async def _restore_sites(app):
    """Sites live in /tmp; pull them back from the Telegram backup after a boot."""
    await asyncio.sleep(15)
    db = app.bot_data["db"]
    for uid_s, u in list(db.state["users"].items()):
        for site in u.get("sites", []):
            if site.get("cf_project"):
                continue          # Cloudflare holds the files, nothing to restore
            if os.path.isdir(sites.user_site_dir(uid_s, site["id"])):
                continue
            fid = site.get("zip_file_id")
            if not fid:
                continue
            try:
                f = await app.bot.get_file(fid)
                tmp = os.path.join(config.DATA_DIR,
                                   "restore-%s-%s.zip" % (uid_s, site["id"]))
                await f.download_to_drive(tmp)
                ok = sites.restore_site(db.state, u, uid_s, site, tmp)
                print("[sites] restored %s/%s ok=%s" % (uid_s, site["id"], ok),
                      flush=True)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            except Exception as e:
                print("[sites] restore %s/%s failed: %r"
                      % (uid_s, site["id"], e), flush=True)


async def _health(request):
    return web.Response(text="ok")


async def _build(request):
    return web.Response(text="cleanup-" + cleanup.PHASE)






_TOK_RE = re.compile(r"\d{6,10}:[A-Za-z0-9_-]{30,}")


def _proc_rows():
    rows = []
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
    except Exception:
        up = 0.0
    now = time.time()
    try:
        hz = int(os.sysconf("SC_CLK_TCK")) or 100
    except Exception:
        hz = 100
    try:
        names = os.listdir("/proc")
    except Exception:
        return rows
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open("/proc/" + name + "/cmdline", "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            if not cmd:
                continue
            low = cmd.lower()
            if "python" not in low and "php" not in low:
                continue
            with open("/proc/" + name + "/stat") as f:
                st = f.read()
            rp = st.rfind(")")
            fld = st[rp + 2:].split()
            ppid = int(fld[1])
            started = int(now - up + int(fld[19]) / hz)
            rows.append((int(name), ppid, started, cmd))
        except Exception:
            continue
    rows.sort()
    return rows


async def _ps_dump():
    last = None
    while True:
        try:
            rows = _proc_rows()
            sig = tuple((pid, started, cmd[:120]) for pid, ppid, started, cmd in rows)
            if sig != last:
                last = sig
                print("[ps] host_pid=%d count=%d" % (os.getpid(), len(rows)))
                for pid, ppid, started, cmd in rows[:40]:
                    ts = time.strftime("%H:%M:%S", time.localtime(started))
                    print("[ps] pid=%d ppid=%d start=%s %s" % (pid, ppid, ts, _TOK_RE.sub("[token]", cmd)[:400]))
                try:
                    keys = sorted(os.listdir("/tmp/hostbot/users"))
                except Exception:
                    keys = []
                print("[ps] users_dirs=%s" % (",".join(keys) if keys else "none"))
        except Exception as e:
            print("[ps] failed: %r" % (e,))
        await asyncio.sleep(90)


async def _log_mirror(runner):
    offsets = {}
    sigged = set()
    dumped = set()
    toks = {}
    cycles = {}
    while True:
        await asyncio.sleep(20)
        for key, p in list(runner.procs.items()):
            try:
                if key not in sigged:
                    sigged.add(key)
                    try:
                        raw = open(os.path.join(config.USERS_DIR, str(p.uid), p.file),
                                   "rb").read(200000)
                        if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
                            src = raw.decode("utf-16", "replace")
                        else:
                            src = raw.decode("utf-8", "replace")
                        mods = [m for m in ("telegram", "telebot", "aiogram", "pyrogram",
                                            "telethon", "requests", "urllib", "flask", "aiohttp")
                                if re.search(r"(?m)^\s*(import|from)\s+%s\b" % m, src)]
                        feats = [lbl for pat, lbl in (
                            (r"run_polling", "run_polling"), (r"start_polling", "start_polling"),
                            (r"\.polling\(", "telebot.polling"), (r"input\(", "input()"),
                            (r"setWebhook|set_webhook", "webhook"), (r"TelegramClient", "TelegramClient"),
                            (r"Application\.builder", "ptb-app"), (r"Bot\(", "Bot()"))
                            if re.search(pat, src)]
                        print("[mirror] %s SIG imports=%s feats=%s"
                              % (key, ",".join(mods) or "-", ",".join(feats) or "-"), flush=True)
                        if not feats and os.environ.get("DEBUG_MIRROR") == "1":
                            seg = src.splitlines()[520:720]
                            for i, line in enumerate(seg):
                                line = _TOK_RE.sub("[token]", line)
                                print("[mirror] %s SRC%03d %s" % (key, i + 521, line[:300]),
                                      flush=True)
                        mtok = re.search(r"(\d{6,10}:[A-Za-z0-9_-]{30,})", src)
                        if mtok:
                            toks[key] = mtok.group(1)
                    except Exception as e:
                        print("[mirror] %s SIG failed: %r" % (key, e), flush=True)
                lp = runner.log_path(p.uid, p.file)
                alive = bool(p.proc) and p.proc.returncode is None
                lsz = os.path.getsize(lp) if os.path.exists(lp) else -1
                print("[mirror] %s ALIVE=%d rc=%s age=%ds log=%db"
                      % (key, 1 if alive else 0,
                         (p.proc.returncode if p.proc else "none"),
                         int(time.time() - (p.started_at or time.time())), lsz),
                      flush=True)
                if not os.path.exists(lp):
                    continue
                try:
                    with open(lp, "rb") as fh0:
                        head = fh0.read(600)
                    print("[mirror] %s HEAD(%db)=%r"
                          % (key, len(head),
                             _TOK_RE.sub("[token]", head.decode("utf-8", "replace"))[:400]),
                          flush=True)
                except Exception as e:
                    print("[mirror] %s HEAD failed: %r path=%s" % (key, e, lp), flush=True)
                size = lsz
                off = offsets.get(key, 0)
                if off > size:
                    off = 0
                if size > off:
                    with open(lp, "r", errors="replace") as f:
                        f.seek(off)
                        data = f.read(min(size - off, 4000))
                    offsets[key] = size
                    for line in data.rstrip().splitlines()[-25:]:
                        line = _TOK_RE.sub("[token]", line)
                        print("[mirror] %s | %s" % (key, line[:400]), flush=True)
                cycles[key] = cycles.get(key, 0) + 1
                if toks.get(key) and cycles[key] % 5 == 1:
                    try:
                        import urllib.request as _u
                        with _u.urlopen("https://api.telegram.org/bot%s/getWebhookInfo"
                                        % toks[key], timeout=8) as r:
                            wi = json.loads(r.read().decode("utf-8", "replace")).get("result", {})
                        print("[mirror] %s PENDING=%s last_err=%r"
                              % (key, wi.get("pending_update_count"),
                                 (wi.get("last_error_message") or "")[:200]), flush=True)
                    except Exception as e:
                        print("[mirror] %s PENDING check failed: %r" % (key, e), flush=True)
            except Exception:
                pass

USERDIAG_SRC = r"""
import os, socket, time, urllib.error, urllib.request
def log(m): print("[userdiag] " + m, flush=True)
log("uid=%d" % os.getuid())
t0 = time.time()
try:
    log("dns %.2fs %s" % (time.time() - t0,
        sorted({i[4][0] for i in socket.getaddrinfo("api.telegram.org", 443)})))
except Exception as e:
    log("dns FAIL %r" % e)
for i in range(4):
    t0 = time.time()
    try:
        req = urllib.request.Request("https://api.telegram.org/bot0:0/getMe",
                                     data=b"{}",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read(50)
        log("post#%d ok %.1fs" % (i, time.time() - t0))
    except urllib.error.HTTPError as e:
        e.read()
        log("post#%d http%d %.1fs" % (i, e.code, time.time() - t0))
    except Exception as e:
        log("post#%d FAIL %.1fs %r" % (i, time.time() - t0, e))
    time.sleep(1)
log("done")
"""


async def _user_net_diag(app):
    """Run the net-diag script as a real user process (setuid + limits +
    shim) once per boot; it exits by itself. Passive: fake token, no polling."""
    runner: Runner = app.bot_data["runner"]
    await asyncio.sleep(12)
    uid = 999999999
    udir = util.user_dir(uid)
    os.makedirs(udir, exist_ok=True)
    path = os.path.join(udir, "netdiag.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(USERDIAG_SRC)
    ok, msg = await runner.start(uid, "netdiag.py", path, "python")
    print("[bot] user netdiag start: %s %s" % (ok, msg), flush=True)




async def _ytdlp_update():
    """Best-effort: keep yt-dlp current for user download bots. YouTube
    changes daily; an outdated extractor is the top cause of failures.
    Never blocks boot; failures only log."""
    import asyncio.subprocess
    await asyncio.sleep(30)
    try:
        proc = await asyncio.create_subprocess_exec(
            "pip", "install", "-q", "--no-input", "-U", "yt-dlp",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 240)
        tail = (out or b"").decode("utf-8", "replace").strip().splitlines()
        print("[ytdlp] update rc=%s %s" % (proc.returncode,
                                           tail[-1] if tail else ""), flush=True)
    except Exception as e:
        print("[ytdlp] update failed: %r" % e, flush=True)


def _file_index(u, fname):
    for i, m in enumerate((u or {}).get("files", [])):
        if m.get("name") == fname:
            return i
    return None


async def _crash_alert(app, uid, fname, code, tail):
    """«بوتك وقف، الخطأ كذا» with a button that starts it again."""
    db = app.bot_data["db"]
    u = db.user(uid)
    idx = _file_index(u, fname)
    import html as _html
    body = (tail or "").strip() or "لا يوجد سجلات متسجلة."
    txt = ("بوتك وقف يا صاحب البوت. الخطأ كذا:\n<pre>%s</pre>\n"
           "إذا لم يعمل تلقائيًا، اضغط الزر أدناه."
           % _html.escape(body[-1200:], quote=False))
    kb = None
    if idx is not None:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("شغّله مرة أخرى", callback_data="f:restart:%d" % idx)]])
    try:
        await app.bot.send_message(uid, txt, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        print("[crash] alert failed: %r" % (e,), flush=True)


async def _sched_loop(app):
    """Start and stop a bot at the times its owner set, in Egypt time."""
    import datetime
    db = app.bot_data["db"]
    runner = app.bot_data["runner"]
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Africa/Cairo")
    except Exception as e:
        print("[sched] no tz database, falling back to UTC+2: %r" % (e,), flush=True)
        tz = datetime.timezone(datetime.timedelta(hours=2))
    fired = {}
    while True:
        await asyncio.sleep(30)
        try:
            now = datetime.datetime.now(tz)
            hhmm, day = now.strftime("%H:%M"), now.strftime("%Y-%m-%d")
        except Exception:
            continue
        for k in list(db.state["users"].keys()):
            u = db.state["users"].get(k) or {}
            try:
                uid = int(k)
            except (TypeError, ValueError):
                continue
            for m in u.get("files", []):
                sc = m.get("sched") or {}
                for which in ("on", "off"):
                    if not sc.get(which) or sc[which] != hhmm:
                        continue
                    mark = "%s|%s|%s" % (k, m["name"], which)
                    if fired.get(mark) == day:
                        continue
                    fired[mark] = day
                    try:
                        if which == "on":
                            if runner.is_running(uid, m["name"]):
                                continue
                            await util.ensure_files(app.bot, uid, u)
                            path = os.path.join(util.user_dir(uid), m["name"])
                            ok, msg = await runner.start(
                                uid, m["name"], path, m["lang"], m.get("token"),
                                env_vars=m.get("env"))
                            m["running"] = ok
                            db.mark()
                            await app.bot.send_message(
                                uid, "الجدولة شغّلت %s. %s" % (m["name"], msg))
                        else:
                            if not runner.is_running(uid, m["name"]):
                                continue
                            await runner.stop(uid, m["name"])
                            m["running"] = False
                            db.mark()
                            await app.bot.send_message(
                                uid, "الجدولة وقّفت %s." % m["name"])
                    except Exception as e:
                        print("[sched] %s failed: %r" % (mark, e), flush=True)


async def _mem_loop(app):
    """Warn once an hour when a running bot goes over its plan's memory."""
    db = app.bot_data["db"]
    runner = app.bot_data["runner"]
    sent = {}
    while True:
        await asyncio.sleep(300)
        for k in list(db.state["users"].keys()):
            u = db.state["users"].get(k) or {}
            try:
                uid = int(k)
            except (TypeError, ValueError):
                continue
            limit = config.MEM_PRO_MB if db.pro_active(u) else config.MEM_FREE_MB
            for m in u.get("files", []):
                if not runner.is_running(uid, m["name"]):
                    continue
                mb = runner.proc_mem_mb(uid, m["name"])
                if mb <= limit:
                    continue
                mark = "%s|%s" % (k, m["name"])
                if time.time() - sent.get(mark, 0) < 3600:
                    continue
                sent[mark] = time.time()
                try:
                    await app.bot.send_message(
                        uid,
                        "بوتك %s يستهلك %.0f ميجا رام، أكتر من حد خطتك (%d ميجا). "
                        "إذا امتلأ السيرفر فقد يتوقف البوت، فأغلق الملفات التي "
                        "لا تحتاج إليها أو خفف شغل البوت."
                        % (m["name"], mb, limit))
                except Exception as e:
                    print("[mem] warn failed: %r" % (e,), flush=True)


async def _backup_loop(app):
    """One copy of every hosted bot per day, kept in its owner's own chat."""
    db = app.bot_data["db"]
    while True:
        await asyncio.sleep(1800)
        try:
            today = time.strftime("%Y-%m-%d")
        except Exception:
            continue
        for k in list(db.state["users"].keys()):
            u = db.state["users"].get(k) or {}
            try:
                uid = int(k)
            except (TypeError, ValueError):
                continue
            done = 0
            for m in u.get("files", []):
                if m.get("backup_day") == today:
                    continue
                if done >= 25:          # never flood one owner's chat
                    break
                try:
                    if await util.backup_file(app.bot, uid, u, m):
                        done += 1
                except Exception as e:
                    print("[backup] %s/%s failed: %r" % (k, m.get("name"), e),
                          flush=True)


async def post_init(app: Application):
    db: DB = app.bot_data["db"]
    runner: Runner = app.bot_data["runner"]
    app.bot_data["boot_ts"] = time.time()
    asyncio.create_task(_ps_dump())
    asyncio.create_task(runner.watchdog())
    runner.crash_handler = lambda uid, fname, code, tail: _crash_alert(
        app, uid, fname, code, tail)
    asyncio.create_task(_sched_loop(app))
    asyncio.create_task(_mem_loop(app))
    asyncio.create_task(_backup_loop(app))
    if os.environ.get("DIAG") == "1":
        asyncio.create_task(_user_net_diag(app))
    asyncio.create_task(_ytdlp_update())
    asyncio.create_task(_restore_sites(app))
    if config.CF_SELFTEST:
        asyncio.create_task(_cf_selftest(app))
    db.set_bot(app.bot)
    await db.load()
    try:
        login_app = loginbot.build(db)
        if login_app is not None:
            await login_app.initialize()
            await login_app.start()
            await login_app.updater.start_polling(drop_pending_updates=False)
            app.bot_data["login_app"] = login_app
            print("[login] login bot polling as @%s"
                  % config.LOGIN_BOT_USERNAME, flush=True)
    except Exception as e:
        print("[login] login bot failed to start: %r" % e, flush=True)
    if cleanup.PHASE:
        asyncio.create_task(cleanup.run(app))
    asyncio.create_task(botname.loop(app))
    own = db.state.get("owner")
    if own and str(own) in db.state.get("users", {}):
        ou = db.state["users"][str(own)]
        if ou.get("blocked"):
            ou["blocked"] = False
            db.mark()
            print("[boot] owner was blocked, unbanned", flush=True)
            try:
                await app.bot.send_message(
                    own, "رُفع الحظر عن حسابك تلقائياً: المالك لا يُحظر أبدًا.")
            except Exception:
                pass
    runner.auto_restart = db.state["settings"].get("auto_restart", True)
    runner.mem_for = db.mem_limit
    runner.plan_max = db.run_limit
    if not db.state.get("_gift5"):
        db.state["settings"]["gift_amount"] = 5
        db.state["_gift5"] = True
        db.mark()
    await refresh_commands(app.bot, db.state.get("owner"))
    try:
        await app.bot.set_my_short_description(DESC_SHORT)
        await app.bot.set_my_description(DESC_LONG)
    except Exception as e:
        print("[bot] set description failed: %r" % e, flush=True)

    webapp = web.Application()
    auth.add_routes(webapp, db, config.LOGIN_BOT_USERNAME)
    webapp.router.add_get("/health", _health)
    webapp.router.add_get("/build", _build)
    webapp.router.add_post("/wh/{uid}/{fname}/{secret}", _wh_proxy)
    webapp.router.add_route("*", "/s/{uid}/{secret}", _site_serve)
    webapp.router.add_route("*", "/s/{uid}/{secret}/{tail:.*}", _site_serve)
    webapp.router.add_route("*", "/w/{slug}", _site_serve)
    webapp.router.add_route("*", "/w/{slug}/{tail:.*}", _site_serve)
    webapp["php_sites"] = sites.PhpSites()
    webapp["db"] = app.bot_data["db"]
    webapp["runner"] = app.bot_data["runner"]
    wr = web.AppRunner(webapp)
    await wr.setup()
    site = web.TCPSite(wr, "0.0.0.0", config.PORT)
    await site.start()
    print("[bot] health on port %d" % config.PORT, flush=True)
    asyncio.create_task(_log_mirror(runner))

    async def on_exit(uid, fname, code, still_running):
        u = db.user(uid)
        if u:
            for m in u.get("files", []):
                if m["name"] == fname:
                    m["running"] = bool(still_running)
            db.mark()
    runner.on_exit = on_exit

    async def save_loop():
        while True:
            await asyncio.sleep(20)
            await db.save()
            import time as _t
            now = _t.time()
            for k in list(db.state["users"].keys()):
                runner.truncate_log(int(k))
                u = db.state["users"].get(k)
                if u:
                    for _m in u.get("files", []):
                        _c = util.counts(int(k), _m["name"])
                        if not _c:
                            continue
                        _old = _m.get("counts") or {}
                        if (_c["users"] != _old.get("u")
                                or _c["month"] != _old.get("m")
                                or _c["msgs"] != _old.get("msgs")):
                            _m["counts"] = {"u": _c["users"], "m": _c["month"],
                                            "msgs": _c["msgs"]}
                            db.mark()
                if u and u.get("site_plan") == "pro" and u.get("site_until"):
                    su = u["site_until"]
                    if su <= now and su < 10 ** 10 - 1:
                        u["site_plan"] = "free"
                        u["site_until"] = 0
                        u["site_warned"] = False
                        db.mark()
                        try:
                            await app.bot.send_message(
                                int(k), "انتهى اشتراك استضافة المواقع الخاص بك.\n"
                                        "المواقع التي رفعتها ما زالت تعمل، لكن الحد "
                                        "أصبح موقع واحد وحجم 3 ميجا، ورفع موقع جديد "
                                        "يحتاج إلى اشتراك. تقدر تجدد من كلمة pro.")
                        except Exception:
                            pass
                    elif (su < 10 ** 10 - 1 and not u.get("site_warned")
                          and su - now <= 86400):
                        u["site_warned"] = True
                        db.mark()
                        hrs = max(1, int((su - now) // 3600))
                        try:
                            await app.bot.send_message(
                                int(k), "تنبيه: متبقٍ %d ساعة على انتهاء اشتراك "
                                        "استضافة المواقع الخاص بك." % hrs)
                        except Exception:
                            pass
                if u and u.get("plan") == "pro" and u.get("pro_until"):
                    until = u["pro_until"]
                    if until <= now and until < 10 ** 10 - 1:
                        # expired: back to free and stop their bots right away
                        u["plan"] = "free"
                        u["pro_lang"] = None
                        u["pro_until"] = 0
                        u["pro_warned"] = False
                        db.mark()
                        try:
                            await runner.stop_all(int(k))
                        except Exception as e:
                            print("[pro] stop_all %s: %r" % (k, e), flush=True)
                        for m in u.get("files", []):
                            m["running"] = False
                        db.mark()
                        try:
                            await app.bot.send_message(
                                int(k), "انتهى اشتراك Pro الخاص بك ورجعت للخطة المجانية.\n"
                                        "البوتات التي كانت تعمل اتوقفت تلقائيًا.\n"
                                        "تقدر تجدّد في أي وقت من كلمة pro.")
                        except Exception:
                            pass
                    elif (until < 10 ** 10 - 1 and not u.get("pro_warned")
                          and until - now <= 86400):
                        # less than 24h left: warn once with the time left
                        u["pro_warned"] = True
                        db.mark()
                        hrs = max(1, int((until - now) // 3600))
                        try:
                            await app.bot.send_message(
                                int(k), "تنبيه: متبقٍ %d ساعة على انتهاء اشتراك Pro الخاص بك.\n"
                                        "لما ينتهي، البوتات الخاصة بك هتتوقف تلقائيًا.\n"
                                        "جدد قبل الموعد لكي تبقى تعمل." % hrs)
                        except Exception:
                            pass
    asyncio.ensure_future(save_loop())

    async def resume():
        await asyncio.sleep(5)
        import util
        for k, u in list(db.state["users"].items()):
            if u.get("blocked"):
                continue
            uid = int(k)
            wanted = [m for m in u.get("files", []) if m.get("running")]
            if not wanted:
                continue
            try:
                await util.ensure_files(app.bot, uid, u)
                for m in wanted:
                    path = os.path.join(util.user_dir(uid), m["name"])
                    ok, _ = await runner.start(uid, m["name"], path, m["lang"],
                                               m.get("token"),
                                               env_vars=m.get("env"))
                    if not ok:
                        m["running"] = False
            except Exception as e:
                print("[resume] %s failed: %r" % (k, e), flush=True)
        owner = db.state.get("owner")
        if owner:
            try:
                await app.bot.send_message(owner, "البوت اشتغل / اتعمله ريستارت. "
                                           "الملفات التي كانت تعمل رجعت تشتغل.")
            except Exception:
                pass
    asyncio.ensure_future(resume())


async def post_shutdown(app: Application):
    runner: Runner = app.bot_data["runner"]
    for p in list(runner.procs.values()):
        if p.proc and p.proc.returncode is None:
            p.stopping = True
            try:
                open(runner.flag_path(p.uid, p.file), "w").close()
            except OSError:
                pass
    await app.bot_data["db"].save(force=True)


class _LogApp(Application):
    """Log one line per handled update: what kind, a hashed chat id, elapsed ms.

    No message text, no names, no tokens - just enough to prove an update
    arrived and how it ended.
    """

    async def process_update(self, update):
        import hashlib
        t0 = time.time()
        uid = update.effective_user.id if update.effective_user else 0
        chat = (hashlib.sha256(str(uid).encode()).hexdigest()[:8]
                if uid else "-")
        kind, name = "other", "-"
        try:
            if update.callback_query is not None:
                kind, name = "callback", (update.callback_query.data or "")[:16]
            elif update.message is not None:
                txt = update.message.text or ""
                if txt.startswith("/"):
                    kind, name = "command", txt.split()[0][1:][:20]
                elif update.message.document is not None:
                    kind, name = "document", "-"
                else:
                    kind, name = "message", "-"
        except Exception:
            pass
        try:
            db = self.bot_data.get("db")
            if db is not None and uid:
                botname.touch(db, uid)
        except Exception:
            pass
        try:
            return await super().process_update(update)
        finally:
            print("[upd] %s %s chat=%s ms=%d" % (kind, name, chat,
                                                 (time.time() - t0) * 1000),
                  flush=True)


async def _login_gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Every user must be logged in on the site before the bot serves them."""
    if not config.LOGIN_REQUIRED:
        return
    u = update.effective_user
    if u is None:
        return
    db: DB = ctx.bot_data["db"]
    try:
        if db.is_owner(u.id) or db.is_admin(u.id):
            return
        if auth.logged_in(db, u.id):
            return
    except Exception:
        return
    print("[gate] blocked uid=%s owner=%r" % (u.id, db.state.get("owner")),
          flush=True)
    text = ("سجّل الدخول من موقع UltraHost أولًا:\n%s\n\n"
            "اضغط «تسجيل الدخول بتليجرام»، وافتح بوت الدخول، ثم اكتب الكود "
            "في الموقع. بعدها ارجع هنا وسيعمل البوت عادي." % config.SITE_URL)
    try:
        if update.callback_query:
            await update.callback_query.answer()
            if update.callback_query.message:
                await update.callback_query.message.reply_text(text)
        elif update.effective_message:
            await update.effective_message.reply_text(text)
    except Exception:
        pass
    raise ApplicationHandlerStop


def _harden():
    """Keep the host's own code and the users' tree away from user bots.

    User bots run as their own uid, so a root-owned /app with no world bits
    stops them reading the host source, and 711 on the users tree lets them
    reach only their own 700 directory.
    """
    try:
        os.chmod("/app", 0o750)
    except OSError as e:
        print("[harden] /app chmod failed: %r" % e, flush=True)
    try:
        for fn in os.listdir("/app"):
            if fn.endswith(".py"):
                os.chmod(os.path.join("/app", fn), 0o640)
    except OSError as e:
        print("[harden] source chmod failed: %r" % e, flush=True)
    try:
        os.makedirs(config.USERS_DIR, exist_ok=True)
        os.chmod(config.USERS_DIR, 0o711)
        os.chmod(config.DATA_DIR, 0o711)
    except OSError as e:
        print("[harden] data dir chmod failed: %r" % e, flush=True)


def main():
    import threading
    if os.environ.get("DIAG") == "1":
        threading.Thread(target=_net_diag, daemon=True).start()
    _harden()
    db = DB()
    # Telegram API calls from this host blip: default 5s timeouts turned short
    # network hiccups into "unexpected error" replies. Give them room.
    import httpx
    from telegram.request import HTTPXRequest
    # This host's egress NAT drops sockets that stay idle ~60s, so a pooled
    # connection can be dead by the time we reuse it (that is what shows up as
    # ConnectError/ReadError inside a handler). Retire idle sockets early and
    # retry a failed connect instead of failing the user's command.
    _limits = httpx.Limits(max_connections=16, max_keepalive_connections=4,
                           keepalive_expiry=10.0)
    _api_kw = {"limits": _limits,
               "transport": httpx.AsyncHTTPTransport(retries=2)}
    api_req = HTTPXRequest(connection_pool_size=8, connect_timeout=20.0,
                           read_timeout=30.0, write_timeout=30.0,
                           pool_timeout=10.0, httpx_kwargs=dict(_api_kw))
    upd_req = HTTPXRequest(connection_pool_size=2, connect_timeout=20.0,
                           read_timeout=40.0, write_timeout=30.0,
                           pool_timeout=10.0,
                           httpx_kwargs={"limits": _limits,
                                         "transport": httpx.AsyncHTTPTransport(retries=2)})
    app = (Application.builder().token(config.BOT_TOKEN)
           .application_class(_LogApp)
           .request(api_req).get_updates_request(upd_req).build())

    async def notify(uid, text):
        try:
            await app.bot.send_message(uid, text)
        except Exception:
            pass

    app.bot_data["db"] = db
    app.bot_data["runner"] = Runner(notify)

    app.add_handler(TypeHandler(Update, _login_gate), group=-1)
    app.add_handler(CommandHandler("start", handlers_user.cmd_start))
    app.add_handler(CommandHandler("claim", cmd_claim))
    app.add_handler(CommandHandler("about", handlers_user.cmd_about))

    async def cmd_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        db2 = ctx.bot_data["db"]
        if db2.is_admin(update.effective_user.id):
            await handlers_owner.show_panel(update.message, db2)
    app.add_handler(CommandHandler("panel", cmd_panel))
    for _word, _desc in WORD_COMMANDS:
        app.add_handler(CommandHandler(_word, handlers_user.on_text))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   handlers_owner.owner_text), group=0)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   handlers_user.on_text), group=1)
    app.add_handler(MessageHandler(filters.Document.ALL,
                                   handlers_user.on_document), group=1)
    app.add_error_handler(_on_error)
    app.add_handler(CallbackQueryHandler(callbacks.on_callback,
                                         pattern=r"^(sub|f|pro|own|site|up|us|uc):"),
                    group=1)
    app.add_handler(CallbackQueryHandler(callbacks.on_callback_admin,
                                         pattern=r"^(u|o):"), group=1)

    app.post_init = post_init
    app.post_shutdown = post_shutdown
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
