"""Runs each user's bot files as limited subprocesses, with auto-restart and logs.

Processes are keyed per (user, file): each uploaded file runs on its own with its
own log and its own optional BOT_TOKEN environment value.
"""
import asyncio
import os
import resource
import time

import config

MAX_LOG = 200 * 1024
_CURRENT_UID = [0]


def _alloc_num(uid):
    return 20000 + (int(uid) % 40000)


def _limits():
    n = _alloc_num(_CURRENT_UID[0])
    os.setgid(n)
    os.setuid(n)
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (3600,) * 2)
    resource.setrlimit(resource.RLIMIT_NPROC, (64,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (128,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (50 * 1024 * 1024,) * 2)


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


class Runner:
    def __init__(self, notify):
        self.procs = {}             # "uid|file" -> Proc
        self.notify = notify        # async func(uid, text)
        self.on_exit = None         # async func(uid, fname, code, still_running)

    @staticmethod
    def _key(uid, fname):
        return "%s|%s" % (uid, fname)

    def running_count(self):
        return sum(1 for p in self.procs.values() if p.proc and p.proc.returncode is None)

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

    async def start(self, uid, fname, path, lang, token=None):
        if self.is_running(uid, fname):
            return True, "شغال بالفعل"
        if self.running_count() >= config.MAX_RUNNING:
            return False, "السيرفر ممتلئ دلوقتي، جرب تاني بعد شوية"
        udir = path.rsplit("/", 1)[0]
        n = _alloc_num(uid)
        _CURRENT_UID[0] = uid
        for root, _dirs, files in os.walk(udir):
            os.chown(root, n, n)
            os.chmod(root, 0o700)
            for fn in files:
                fp = os.path.join(root, fn)
                os.chown(fp, n, n)
                os.chmod(fp, 0o600)
        log = open(self.log_path(uid, fname), "ab", buffering=0)
        cmd = ["python3", "-u", path] if lang == "python" else ["php", path]
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
               "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "BOT_TOKEN": token or ""}
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=log, stderr=asyncio.subprocess.STDOUT,
                cwd=udir, env=env, preexec_fn=_limits)
        except Exception as e:
            return False, "مش قادر أشغّل الملف: %s" % e
        key = self._key(uid, fname)
        p = self.procs.get(key) or Proc(uid, fname)
        p.proc, p.stopping, p.started_at, p.token = proc, False, time.time(), token
        self.procs[key] = p
        if p.monitor is None or p.monitor.done():
            p.monitor = asyncio.ensure_future(self._watch(p))
        return True, "اتشغّل"

    async def stop(self, uid, fname):
        p = self.procs.get(self._key(uid, fname))
        if not p or not p.proc or p.proc.returncode is not None:
            return False, "مش شغال"
        p.stopping = True
        for sig in ("term", "kill"):
            try:
                if sig == "term":
                    p.proc.terminate()
                else:
                    p.proc.kill()
            except (ProcessLookupError, PermissionError) as e:
                print("[runner] %s %s/%s: %r" % (sig, uid, fname, e), flush=True)
            try:
                await asyncio.wait_for(asyncio.shield(p.proc.wait()), timeout=5)
                return True, "اتوقف"
            except asyncio.TimeoutError:
                continue
        if p.proc.returncode is None:
            return False, "السيرفر رفض يوقف العملية. جرب إعادة التشغيل أو استنى شوية."
        return True, "اتوقف"

    async def stop_all(self, uid):
        n = 0
        for p in list(self.procs.values()):
            if p.uid == uid and p.proc and p.proc.returncode is None:
                await self.stop(uid, p.file)
                n += 1
        return n

    async def _watch(self, p):
        proc = p.proc
        code = await proc.wait()
        if p.stopping:
            return
        if code == 0:
            if self.on_exit:
                await self.on_exit(p.uid, p.file, code, False)
            await self.notify(p.uid, "الملف %s خلّص شغله واتقفل." % p.file)
            return
        now = time.time()
        p.restarts = [t for t in p.restarts if now - t < 3600]
        if len(p.restarts) >= 5:
            if self.on_exit:
                await self.on_exit(p.uid, p.file, code, False)
            await self.notify(p.uid, "الملف %s بيقع كتير، وقّفته. راجع السجلات وعدّل الكود."
                              % p.file)
            return
        p.restarts.append(now)
        delay = min(5 * len(p.restarts), 300)
        await asyncio.sleep(delay)
        if p.stopping or not (p.proc is proc):
            return
        await self.notify(p.uid, "الملف %s وقع (كود %s)، بشغّله تاني..." % (p.file, code))
        p.proc = None
        path = os.path.join(config.USERS_DIR, str(p.uid), p.file)
        lang = "python" if p.file.endswith(".py") else "php"
        if os.path.exists(path):
            ok, msg = await self.start(p.uid, p.file, path, lang, p.token)
            if not ok:
                if self.on_exit:
                    await self.on_exit(p.uid, p.file, code, False)
                await self.notify(p.uid, "مش قادر أعيد تشغيل %s: %s" % (p.file, msg))

    def tail_log(self, uid, fname, lines=30):
        lp = self.log_path(uid, fname)
        if not os.path.exists(lp):
            return "مفيش سجلات لسه."
        with open(lp, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8000))
            data = f.read().decode("utf-8", "replace")
        out = "\n".join(data.splitlines()[-lines:]).strip()
        return out[-3500:] if out else "مفيش سجلات لسه."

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
