"""Runs each user's bot files as limited subprocesses, with auto-restart and logs.

Processes are keyed per (user, file): each uploaded file runs on its own with its
own log and its own optional BOT_TOKEN environment value.
"""
import asyncio
import os
import re
import resource
import time

import config

MAX_LOG = 200 * 1024
_CURRENT_UID = [0]

PIP_NAMES = {"telebot": "pyTelegramBotAPI", "PIL": "Pillow", "cv2": "opencv-python-headless",
             "bs4": "beautifulsoup4", "yaml": "pyyaml", "Crypto": "pycryptodome",
             "sklearn": "scikit-learn", "dotenv": "python-dotenv"}


_UID_MAP = {}          # telegram id -> OS uid, allocated once per process
_UID_NEXT = [20000]


def _alloc_num(uid):
    """A unique OS uid per Telegram id, never derived from the number itself.

    The old formula (20000 + uid % 40000) made two accounts 40000 apart share
    one uid, which is a full cross-account read/write. Allocation is sequential
    and remembered for the life of the process; every start re-chowns the
    user's own tree, so a new process simply allocates fresh uids.
    """
    key = int(uid)
    got = _UID_MAP.get(key)
    if got is None:
        got = _UID_NEXT[0]
        _UID_NEXT[0] += 1
        _UID_MAP[key] = got
    return got


def _limits_for(uid, mem_mb=256):
    """Build the setuid/limits hook for one specific user.

    Built per spawn so two starts running at the same time can never hand a
    child the wrong uid through a shared global.
    """
    n = _alloc_num(uid)

    def _apply():
        os.setgid(n)
        os.setuid(n)
        cap = int(mem_mb) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        resource.setrlimit(resource.RLIMIT_CPU, (3600,) * 2)
        resource.setrlimit(resource.RLIMIT_NPROC, (64,) * 2)
        resource.setrlimit(resource.RLIMIT_NOFILE, (128,) * 2)
        resource.setrlimit(resource.RLIMIT_FSIZE, (50 * 1024 * 1024,) * 2)

    return _apply


_TOKEN_RE = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")


def extract_token(path):
    """Find a Telegram bot token inside an uploaded file (private, server-side only)."""
    try:
        with open(path, "r", errors="ignore") as f:
            m = _TOKEN_RE.search(f.read(300000))
            return m.group(0) if m else None
    except OSError:
        return None


class Proc:
    def __init__(self, uid, fname):
        self.uid = uid
        self.file = fname
        self.proc = None
        self.monitor = None
        self.stopping = False
        self.restarts = []          # timestamps of recent restarts
        self.started_at = 0
        self.token = None
        self.wh = False
        self.wh_secret = ""
        self.wh_port = 0
        self.path = None
        self.lang = "python"
        self.env = {}


class Runner:
    def __init__(self, notify):
        self.auto_restart = True
        self.mem_for = None
        self.procs = {}             # "uid|file" -> Proc
        self.queue = []             # waiting starts, in arrival order
        self.plan_max = None        # func(uid) -> how many bots at once
        self._draining = False
        self.notify = notify        # async func(uid, text)
        self.on_exit = None         # async func(uid, fname, code, still_running)
        self.crash_handler = None   # async func(uid, fname, code, tail)

    @staticmethod
    def _key(uid, fname):
        return "%s|%s" % (uid, fname)

    def running_count(self):
        return sum(1 for p in self.procs.values() if p.proc and p.proc.returncode is None)

    def max_for(self, uid):
        """Bots this user may run at once (plan limit, never above the server)."""
        try:
            lim = int(self.plan_max(uid)) if self.plan_max else config.RUN_FREE_MAX
        except Exception:
            lim = getattr(config, "RUN_FREE_MAX", 3)
        return max(1, min(lim, config.MAX_RUNNING))

    def queue_pos(self, uid, fname):
        for i, e in enumerate(self.queue):
            if e["uid"] == uid and e["fname"] == fname:
                return i + 1
        return 0

    def is_queued(self, uid, fname=None):
        if fname is None:
            return any(e["uid"] == uid for e in self.queue)
        return any(e["uid"] == uid and e["fname"] == fname for e in self.queue)

    def _enqueue(self, uid, fname, path, lang, token=None, env_vars=None):
        if self.is_queued(uid, fname):
            return False
        self.queue.append({"uid": uid, "fname": fname, "path": path,
                           "lang": lang, "token": token, "env_vars": env_vars})
        return True

    def dequeue(self, uid, fname):
        n = len(self.queue)
        self.queue = [e for e in self.queue
                      if not (e["uid"] == uid and e["fname"] == fname)]
        return len(self.queue) != n

    async def _rebalance(self):
        """Free one slot for a waiting account that has none running."""
        if not self.queue:
            return False
        waiting = {e["uid"] for e in self.queue}
        starved = [u for u in waiting if self.running_for(u) == 0]
        if not starved:
            return False
        fair = max(1, config.MAX_RUNNING // max(1, len(waiting)))
        counts = {}
        for p in self.procs.values():
            if p.proc and p.proc.returncode is None:
                counts[p.uid] = counts.get(p.uid, 0) + 1
        # Anyone holding more than a fair share can lose a bot, even if they
        # also have one waiting: only accounts with nothing running are exempt.
        over = sorted([(c, u) for u, c in counts.items()
                       if u not in starved and c > fair], reverse=True)
        if not over:
            return False
        victim_uid = over[0][1]
        cands = [p for p in self.procs.values()
                 if p.uid == victim_uid and p.proc and p.proc.returncode is None]
        if not cands:
            return False
        victim = min(cands, key=lambda p: p.started_at or 0)
        self._enqueue(victim.uid, victim.file, victim.path, victim.lang,
                      victim.token, victim.env)
        await self.notify(
            victim.uid,
            "البوت %s رجع لقائمة الانتظار مؤقتًا عشان ياخد حسابه مكانه العادل، "
            "وهيرجع يعمل تلقائيًا أول ما مكان يفضى." % victim.file)
        await self.stop(victim.uid, victim.file)
        return True

    async def _drain(self):
        """Start queued bots while there is room, keeping shares fair."""
        if self._draining:
            return
        self._draining = True
        try:
            for _ in range(50):
                if not self.queue:
                    return
                if self.running_count() >= config.MAX_RUNNING:
                    # Full: if a waiting account has nothing running and someone
                    # else holds more than a fair share, free a slot and retry.
                    if await self._rebalance():
                        continue
                    return
                if self.total_mem_mb() > config.MEM_GUARD_MB:
                    return
                waiting = {e["uid"] for e in self.queue}
                fair = max(1, config.MAX_RUNNING // max(1, len(waiting)))
                pick = None
                for e in self.queue:
                    run = self.running_for(e["uid"])
                    if run >= self.max_for(e["uid"]):
                        continue
                    if len(waiting) > 1 and run >= fair:
                        continue
                    pick = e
                    break
                if pick is None:
                    if not await self._rebalance():
                        return
                    continue
                self.queue.remove(pick)
                ok, msg = await self.start(
                    pick["uid"], pick["fname"], pick["path"], pick["lang"],
                    pick.get("token"), pick.get("env_vars"), from_queue=True)
                if not ok:
                    self.queue.insert(0, pick)
                    return
                await self.notify(
                    pick["uid"],
                    "فضي مكان: البوت %s بدأ التشغيل من قائمة الانتظار."
                    % pick["fname"])
        finally:
            self._draining = False

    def running_for(self, uid):
        return sum(1 for p in self.procs.values()
                   if p.uid == uid and p.proc and p.proc.returncode is None)

    def is_running(self, uid, fname=None):
        if fname is None:
            return any(p.uid == uid and p.proc and p.proc.returncode is None
                       for p in self.procs.values())
        p = self.procs.get(self._key(uid, fname))
        return bool(p and p.proc and p.proc.returncode is None)

    def uptime(self, uid, fname):
        p = self.procs.get(self._key(uid, fname))
        if p and p.proc and p.proc.returncode is None and p.started_at:
            return int(time.time() - p.started_at)
        return 0

    def log_path(self, uid, fname):
        safe = fname.replace("/", "_").replace("\\", "_")
        return os.path.join(config.USERS_DIR, str(uid), "run_%s.log" % safe)

    def proc_mem_mb(self, uid, fname):
        p = self.procs.get(self._key(uid, fname))
        if not p or not p.proc or p.proc.returncode is not None:
            return 0.0
        pids = [p.proc.pid]
        try:
            with open("/proc/%d/task/%d/children" % (p.proc.pid, p.proc.pid)) as f:
                pids += [int(x) for x in f.read().split()]
        except (OSError, ValueError):
            pass
        pages = 0
        for pid in pids:
            try:
                with open("/proc/%d/statm" % pid) as f:
                    pages += int(f.read().split()[1])
            except (OSError, ValueError, IndexError):
                pass
        return round(pages * 4096 / 1048576, 1)

    def total_mem_mb(self):
        total = 0.0
        for p in list(self.procs.values()):
            if p.proc and p.proc.returncode is None:
                total += self.proc_mem_mb(p.uid, p.file)
        return round(total, 1)

    def flag_path(self, uid, fname):
        return os.path.join(config.USERS_DIR, str(uid),
                            ".stop_" + fname.replace("/", "_"))

    async def _spawn(self, uid, fname, path, lang, token, udir, wh_port=None, extra_env=None):
        import shlex
        mem_mb = 256
        try:
            if self.mem_for:
                mem_mb = int(self.mem_for(uid)) or 256
        except Exception:
            mem_mb = 256
        n = _alloc_num(uid)
        for root, _dirs, files in os.walk(udir):
            try:
                os.chown(root, n, n, follow_symlinks=False)
                os.chmod(root, 0o700)
            except OSError:
                pass
            for fn in files:
                fp = os.path.join(root, fn)
                if os.path.islink(fp):
                    # A symlink is the user's own file: give them the link,
                    # never the target (that would hand over root-owned files).
                    try:
                        os.lchown(fp, n, n)
                    except OSError:
                        pass
                    continue
                try:
                    os.chown(fp, n, n, follow_symlinks=False)
                    os.chmod(fp, 0o600)
                except OSError:
                    pass
        try:
            os.remove(self.flag_path(uid, fname))
        except OSError:
            pass
        log = open(self.log_path(uid, fname), "ab", buffering=0)
        # Signals to the setuid'd child are refused by this container (EPERM), so
        # the child runs under a same-uid shell shim that watches a stop-flag file
        # and kills its own child when the flag appears. No signals from us needed.
        if wh_port:
            inner_cmd = ["php", "-S", "127.0.0.1:%d" % wh_port, "-t", udir]
        else:
            inner_cmd = ["python3", "-u", path] if lang == "python" else ["php", path]
        inner = " ".join(shlex.quote(c) for c in inner_cmd)
        flag = shlex.quote(self.flag_path(uid, fname))
        # The watcher only kills the child when the stop flag appears; the shell
        # itself waits on the child, so a crash is reaped at once and the real
        # exit code reaches the runner. A "while kill -0 $c" loop never reaps the
        # dead child (kill -0 still succeeds on a zombie), so the wrapper looked
        # alive forever and a crashed bot was reported as running.
        shim = ("%s & c=$!; ( while [ ! -f %s ]; do sleep 0.3; done; "
                "kill $c 2>/dev/null ) & w=$!; wait $c; rc=$?; "
                "kill $w 2>/dev/null; exit $rc" % (inner, flag))
        cmd = ["sh", "-c", shim]
        # No PYTHONPATH=/app: a user bot must not be able to import or read the
        # host's own source, and it never needs it.
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin",
               "HOME": udir, "TMPDIR": udir,
               "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        if token:
            env["BOT_TOKEN"] = token
        env["HOSTBOT_COUNT_FILE"] = os.path.join(
            udir, ".count_%s.json" % fname.replace("/", "_"))
        if extra_env:
            for k, v in extra_env.items():
                k = str(k or "").strip()
                if not k or not (k[0].isalpha() or k[0] == "_"):
                    continue
                if not all(c.isalnum() or c == "_" for c in k):
                    continue
                if k in ("PATH", "HOME", "PYTHONPATH", "LD_PRELOAD"):
                    continue
                env[k] = str(v)[:2000]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=log, stderr=asyncio.subprocess.STDOUT,
            cwd=udir, env=env, preexec_fn=_limits_for(uid, mem_mb))
        return proc

    async def start(self, uid, fname, path, lang, token=None, env_vars=None,
                    from_queue=False):
        if self.is_running(uid, fname):
            return True, "يعمل بالفعل"
        self.dequeue(uid, fname)
        lim = self.max_for(uid)
        if not from_queue and (self.running_for(uid) >= lim
                               or self.running_count() >= config.MAX_RUNNING
                               or self.total_mem_mb() > config.MEM_GUARD_MB):
            if self.running_for(uid) >= lim:
                why = ("عندك %d بوت شغّال بالفعل والحد %d في نفس الوقت."
                       % (self.running_for(uid), lim))
            else:
                why = "السيرفر مشغول الآن."
            self._enqueue(uid, fname, path, lang, token, env_vars)
            return True, ("%s البوت في الانتظار، سيعمل تلقائيًا عند توفر مكان."
                          % why)
        udir = path.rsplit("/", 1)[0]
        key = self._key(uid, fname)
        p = self.procs.get(key) or Proc(uid, fname)
        # A token written inside the file always wins. Injecting a stored or
        # typed token into a file that already carries its own made the bot poll
        # a different bot: the process stayed alive and silent, and nothing
        # polled the real bot's token.
        file_tok = extract_token(path)
        p.token = file_tok or token
        env_token = None if file_tok else token
        self.procs[key] = p
        for attempt in (1, 2):
            try:
                proc = await self._spawn(uid, fname, path, lang, env_token, udir,
                                         extra_env=env_vars)
            except Exception as e:
                return False, "لا أستطيع أشغّل الملف: %s" % e
            p.proc, p.stopping, p.started_at = proc, False, time.time()
            p.path, p.lang = path, lang
            p.env = dict(env_vars or {})
            if p.monitor is None or p.monitor.done():
                p.monitor = asyncio.ensure_future(self._watch(p))
            await asyncio.sleep(3)
            if proc.returncode is None:
                tok = p.token
                await self.stop_token_conflicts(uid, fname, tok)
                who = await self.bot_username(tok)
                if who:
                    return True, "اتشغّل باسم @%s" % who
                return True, "اتشغّل"
            # died instantly: surface the real error
            p.stopping = True
            tail = self.tail_log(uid, fname, lines=20)
            print("[runner] %s/%s died at start (code %s):\n%s"
                  % (uid, fname, proc.returncode, tail[-1200:]), flush=True)
            if attempt == 1 and lang == "python":
                import re as _re
                m = _re.search(r"No module named '([A-Za-z0-9_]{1,40})'", tail)
                if m:
                    # Only a known module name may be installed, and the name is
                    # re-validated: never take a string from the user's log and
                    # hand it to pip as root (that was a root code-execution bug).
                    mod = m.group(1)
                    pip_name = PIP_NAMES.get(mod)
                    if not pip_name:
                        pip_name = None
                        print("[runner] refusing auto install of %r" % mod,
                              flush=True)
                    if pip_name:
                        print("[runner] auto pip install %s for %s/%s"
                              % (pip_name, uid, fname), flush=True)
                        try:
                            pi = await asyncio.create_subprocess_exec(
                                "pip", "install", "--quiet",
                                "--disable-pip-version-check",
                                "--no-input",
                                "--target", os.path.join(udir, ".libs"),
                                pip_name,
                                env={"PATH": "/usr/local/bin:/usr/bin:/bin",
                                     "HOME": udir, "TMPDIR": udir,
                                     "PIP_NO_CACHE_DIR": "1"},
                                cwd=udir, preexec_fn=_limits_for(uid, 256),
                                stdout=asyncio.subprocess.DEVNULL,
                                stderr=asyncio.subprocess.DEVNULL)
                            await asyncio.wait_for(pi.wait(), timeout=120)
                            if pi.returncode == 0:
                                continue
                        except Exception as e:
                            print("[runner] pip install failed: %r" % e,
                                  flush=True)
                    return False, ("الملف يحتاج إلى مكتبة ناقصة (%s) ومحاولة تثبيتها فشلت. "
                                   "آخر سطور الخطأ:\n%s") % (mod, tail[-1200:])
            if proc.returncode == 0:
                return False, (
                    "الملف اشتغل وخلص مباشرة (كود 0) دون ما يبقى يعمل.\n"
                    "إذا كان البوت الخاص بك يعمل بـ webhook (يستقبل التحديثات من تليجرام "
                    "على رابط بدل أن يسأل بنفسه)، فهذا سلوكه الطبيعي وليس خطأ - "
                    "الاستضافة ما زالت تدعم البوتات التي تسأل بنفسها (long-poll) فقط، "
                    "ودعم webhook جاي قريب.\n"
                    "آخر سطور:\n%s") % tail[-1200:]
            return False, "الملف مات فور التشغيل (كود %s). آخر سطور الخطأ:\n%s" % (
                proc.returncode, tail[-1200:])
        return False, "لا أستطيع أشغّل الملف."

    async def bot_username(self, token):
        """Which bot does this token belong to? getMe only, never getUpdates.

        Used to tell the user which bot actually started, so a file whose token
        points at a different bot than the one he is testing shows up at once.
        """
        if not token:
            return ""
        try:
            import json as _json
            import urllib.request as _u
            with _u.urlopen("https://api.telegram.org/bot%s/getMe" % token,
                            timeout=8) as r:
                data = _json.loads(r.read().decode("utf-8", "replace"))
            return ((data.get("result") or {}).get("username") or "").strip()
        except Exception as e:
            print("[runner] getMe failed: %r" % e, flush=True)
            return ""

    async def webhook_info(self, token):
        """pending_update_count from getWebhookInfo. Never getUpdates.

        Reading this does not touch the bot's update queue, so it is safe while
        the user's own process is long-polling.
        """
        if not token:
            return None
        try:
            import json as _json
            import urllib.request as _u
            with _u.urlopen("https://api.telegram.org/bot%s/getWebhookInfo" % token,
                            timeout=8) as r:
                data = _json.loads(r.read().decode("utf-8", "replace"))
            res = data.get("result") or {}
            return {"pending": int(res.get("pending_update_count") or 0),
                    "url": (res.get("url") or "").strip(),
                    "last_error": (res.get("last_error_message") or "").strip()}
        except Exception:
            return None

    async def watchdog(self):
        """Restart a bot whose polling loop died while its process stayed alive.

        A Telegram 409 Conflict kills the polling loop inside libraries like
        python-telegram-bot: the process keeps running, the log stays silent and
        updates stop being fetched. We never call getUpdates to test that (it
        would steal the queue), so the signal is pending_update_count climbing
        on a live process. Two checks in a row, then one restart, then a
        15-minute cooldown per file.
        """
        strikes = {}
        cooldowns = {}
        while True:
            await asyncio.sleep(60)
            for key, p in list(self.procs.items()):
                if not (p.proc and p.proc.returncode is None and p.token and p.path):
                    strikes.pop(key, None)
                    continue
                if p.wh:
                    continue
                if time.time() - p.started_at < 90:
                    continue
                if cooldowns.get(key, 0) > time.time():
                    continue
                info = await self.webhook_info(p.token)
                if info is None or info["url"]:
                    continue
                if info["pending"] <= 0:
                    strikes.pop(key, None)
                    continue
                n = strikes.get(key, 0) + 1
                strikes[key] = n
                print("[watch] %s pending=%d strike=%d last_err=%r"
                      % (key, info["pending"], n, info["last_error"]), flush=True)
                if n < 2:
                    continue
                strikes[key] = 0
                cooldowns[key] = time.time() + 900
                print("[watch] %s polling looks dead -> restart" % key, flush=True)
                try:
                    await self.stop(p.uid, p.file)
                    await asyncio.sleep(2)
                    ok, msg = await self.start(p.uid, p.file, p.path, p.lang, p.token,
                                               env_vars=p.env)
                    print("[watch] %s restart ok=%s msg=%s" % (key, ok, msg), flush=True)
                    if ok:
                        try:
                            await self.notify(
                                p.uid,
                                "الاستقبال في %s كان واقف، فقفلته وشغّلته مرة أخرى. "
                                "أرسل /start مرة أيضًا." % p.file)
                        except Exception:
                            pass
                except Exception as e:
                    print("[watch] restart failed: %r" % (e,), flush=True)

    async def stop_token_conflicts(self, uid, fname, token):
        """Stop the same user's other running files that use the same bot token.
        Two long-poll processes on one token fight over updates (409s) and the
        user sees a broken bot, so starting one quietly stops the duplicate."""
        if not token:
            return
        for key, p in list(self.procs.items()):
            if key == self._key(uid, fname):
                continue
            if p.uid != uid or not p.proc or p.proc.returncode is not None:
                continue
            other = p.token
            if not other:
                other_path = os.path.join(config.USERS_DIR, str(p.uid), p.file)
                other = extract_token(other_path)
            if other and other == token:
                await self.stop(p.uid, p.file)
                await self.notify(
                    uid, "وجدت ملفًا آخر (%s) يعمل بنفس توكن البوت، فأوقفته لكي "
                         "مايحصلش تعارض في التحديثات." % p.file)

    async def set_webhook(self, token, url):
        import aiohttp
        api = "https://api.telegram.org/bot%s/setWebhook" % token
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(api, json={"url": url}) as r:
                    d = await r.json()
                    return bool(d.get("ok")), str(d.get("description", ""))
        except Exception as e:
            return False, repr(e)

    async def delete_webhook(self, token):
        import aiohttp
        api = "https://api.telegram.org/bot%s/deleteWebhook" % token
        try:
            async with aiohttp.ClientSession() as s:
                await s.post(api)
        except Exception:
            pass

    async def start_webhook(self, uid, fname, path, token):
        import secrets
        if self.is_running(uid, fname):
            return False, "الملف يعمل بالفعل"
        base = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
        if not base:
            return False, "لا أستطيع أحدد رابط السيرفر العام."
        if self.running_count() >= config.MAX_RUNNING:
            return False, "السيرفر ممتلئ الآن، حاول مرة أخرى بعد قليلًا"
        if self.total_mem_mb() > config.MEM_GUARD_MB:
            return False, ("السيرفر مشغول الآن والذاكرة شبه متملية. "
                           "حاول مرة أخرى بعد قليلًا أو أغلق ملف من ملفاتك.")
        udir = path.rsplit("/", 1)[0]
        key = self._key(uid, fname)
        p = self.procs.get(key) or Proc(uid, fname)
        p.token = token
        p.wh = True
        p.wh_secret = secrets.token_hex(8)
        p.wh_port = 8700 + (abs(hash(key)) % 500)
        self.procs[key] = p
        try:
            proc = await self._spawn(uid, fname, path, "php", token, udir,
                                     wh_port=p.wh_port)
        except Exception as e:
            p.wh = False
            return False, "لا أستطيع أشغّل سيرفر PHP: %s" % e
        p.proc, p.stopping, p.started_at = proc, False, time.time()
        if p.monitor is None or p.monitor.done():
            p.monitor = asyncio.ensure_future(self._watch(p))
        await asyncio.sleep(2)
        if proc.returncode is not None:
            p.stopping = True
            tail = self.tail_log(uid, fname, lines=20)
            return False, "سيرفر PHP مات فور التشغيل. آخر سطور:\n%s" % tail[-800:]
        url = "%s/wh/%s/%s/%s" % (base, uid, fname, p.wh_secret)
        ok, desc = await self.set_webhook(token, url)
        if not ok:
            return False, "شغّلت سيرفر PHP فقط تليجرام رفض تسجيل الـ webhook: %s" % desc
        return True, "يعمل كـ webhook"

    async def stop(self, uid, fname):
        p = self.procs.get(self._key(uid, fname))
        if not p or not p.proc or p.proc.returncode is not None:
            return False, "لا يعمل"
        p.stopping = True
        try:
            open(self.flag_path(uid, fname), "w").close()
        except OSError as e:
            print("[runner] stop flag %s/%s: %r" % (uid, fname, e), flush=True)
        if p.wh and p.token:
            asyncio.ensure_future(self.delete_webhook(p.token))
        p.wh = False
        try:
            await asyncio.wait_for(asyncio.shield(p.proc.wait()), timeout=6)
            asyncio.ensure_future(self._drain())
            return True, "اتوقف"
        except asyncio.TimeoutError:
            pass
        # flag route failed (old-style process): try signals as a fallback
        for sig in ("term", "kill"):
            try:
                if sig == "term":
                    p.proc.terminate()
                else:
                    p.proc.kill()
            except (ProcessLookupError, PermissionError) as e:
                print("[runner] %s %s/%s: %r" % (sig, uid, fname, e), flush=True)
            try:
                await asyncio.wait_for(asyncio.shield(p.proc.wait()), timeout=4)
                return True, "اتوقف"
            except asyncio.TimeoutError:
                continue
        if p.proc.returncode is None:
            return False, "السيرفر رفض يوقف العملية. جرّب إعادة التشغيل أو استنى قليلًا."
        return True, "اتوقف"

    async def stop_all(self, uid):
        n = 0
        for p in list(self.procs.values()):
            if p.uid == uid and p.proc and p.proc.returncode is None:
                await self.stop(uid, p.file)
                n += 1
        return n

    async def _crash(self, p, code):
        """Tell the owner their bot died, with the error tail and a restart button."""
        tail = ""
        try:
            tail = self.tail_log(p.uid, p.file, lines=12)
        except Exception:
            pass
        if self.crash_handler:
            try:
                await self.crash_handler(p.uid, p.file, code, tail)
                return
            except Exception as e:
                print("[runner] crash handler failed: %r" % (e,), flush=True)
        await self.notify(p.uid, "الملف %s وقع (كود %s)." % (p.file, code))

    async def _watch(self, p):
        try:
            await self._watch_inner(p)
        finally:
            asyncio.ensure_future(self._drain())

    async def _watch_inner(self, p):
        proc = p.proc
        code = await proc.wait()
        if p.stopping:
            return
        if code == 0:
            if self.on_exit:
                await self.on_exit(p.uid, p.file, code, False)
            await self.notify(p.uid, "الملف %s خلّص شغله واتقفل." % p.file)
            return
        if not self.auto_restart:
            if self.on_exit:
                await self.on_exit(p.uid, p.file, code, False)
            await self._crash(p, code)
            return
        now = time.time()
        p.restarts = [t for t in p.restarts if now - t < 3600]
        if len(p.restarts) >= 5:
            if self.on_exit:
                await self.on_exit(p.uid, p.file, code, False)
            await self._crash(p, code)
            return
        p.restarts.append(now)
        delay = min(5 * len(p.restarts), 300)
        await asyncio.sleep(delay)
        if p.stopping or not (p.proc is proc):
            return
        if self.crash_handler:
            try:
                await self.crash_handler(p.uid, p.file, code,
                                         self.tail_log(p.uid, p.file, lines=12))
            except Exception as e:
                print("[runner] crash handler failed: %r" % (e,), flush=True)
        else:
            await self.notify(p.uid, "الملف %s وقع (كود %s)، أعيد تشغيله..."
                              % (p.file, code))
        p.proc = None
        path = os.path.join(config.USERS_DIR, str(p.uid), p.file)
        lang = "python" if p.file.endswith(".py") else "php"
        if os.path.exists(path):
            ok, msg = await self.start(p.uid, p.file, path, lang, p.token,
                                       env_vars=p.env)
            if not ok:
                if self.on_exit:
                    await self.on_exit(p.uid, p.file, code, False)
                await self.notify(p.uid, "لا أستطيع أعيد تشغيل %s: %s" % (p.file, msg))

    def tail_log(self, uid, fname, lines=30):
        lp = self.log_path(uid, fname)
        if not os.path.exists(lp):
            return "لا توجد سجلات بعد."
        with open(lp, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8000))
            data = f.read().decode("utf-8", "replace")
        out = "\n".join(data.splitlines()[-lines:]).strip()
        return out[-3500:] if out else "لا توجد سجلات بعد."

    def truncate_log(self, uid, fname=None):
        if fname is not None:
            paths = [self.log_path(uid, fname)]
        else:
            d = os.path.join(config.USERS_DIR, str(uid))
            paths = [os.path.join(d, fn) for fn in os.listdir(d)
                     if fn.startswith("run_") and fn.endswith(".log")] if os.path.isdir(d) else []
        for lp in paths:
            if os.path.exists(lp) and os.path.getsize(lp) > MAX_LOG:
                with open(lp, "rb") as f:
                    f.seek(-MAX_LOG // 2, 2)
                    tail = f.read()
                with open(lp, "wb") as f:
                    f.write(tail)
