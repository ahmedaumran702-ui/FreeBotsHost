"""Runs each user's bot file as a limited subprocess, with auto-restart and logs."""
import asyncio
import os
import resource
import shutil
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
    def __init__(self, uid):
        self.uid = uid
        self.proc = None
        self.monitor = None
        self.stopping = False
        self.restarts = []          # timestamps of recent restarts
        self.started_at = 0
        self.file = ""


class Runner:
    def __init__(self, notify):
        self.procs = {}             # uid -> Proc
        self.notify = notify        # async func(uid, text)

    def running_count(self):
        return sum(1 for p in self.procs.values() if p.proc and p.proc.returncode is None)

    def is_running(self, uid):
        p = self.procs.get(uid)
        return bool(p and p.proc and p.proc.returncode is None)

    def log_path(self, uid):
        return os.path.join(config.USERS_DIR, str(uid), "run.log")

    async def start(self, uid, path, lang, label):
        if self.is_running(uid):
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
        os.chown(udir, n, n)
        os.chmod(udir, 0o700)
        log = open(self.log_path(uid), "ab", buffering=0)
        cmd = ["python3", "-u", path] if lang == "python" else ["php", path]
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
               "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=log, stderr=asyncio.subprocess.STDOUT,
                cwd=path.rsplit("/", 1)[0], env=env, preexec_fn=_limits)
        except Exception as e:
            return False, "مش قادر أشغّل الملف: %s" % e
        p = self.procs.get(uid) or Proc(uid)
        p.proc, p.stopping, p.started_at, p.file = proc, False, time.time(), label
        self.procs[uid] = p
        if p.monitor is None or p.monitor.done():
            p.monitor = asyncio.ensure_future(self._watch(p))
        return True, "اتشغّل ✅"

    async def stop(self, uid):
        p = self.procs.get(uid)
        if not p or not p.proc or p.proc.returncode is not None:
            return False, "مش شغال"
        p.stopping = True
        try:
            p.proc.terminate()
            await asyncio.wait_for(p.proc.wait(), timeout=6)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                p.proc.kill()
            except ProcessLookupError:
                pass
        return True, "اتوقف ⏹"

    async def restart(self, uid):
        p = self.procs.get(uid)
        label = p.file if p else None
        await self.stop(uid)
        return label

    async def _watch(self, p):
        proc = p.proc
        code = await proc.wait()
        if p.stopping:
            return
        now = time.time()
        p.restarts = [t for t in p.restarts if now - t < 3600]
        if len(p.restarts) >= 5:
            await self.notify(p.uid, "⚠️ البوت بتاعك بيقع كتير، وقّفته. راجع السجلات وعدّل الكود.")
            return
        p.restarts.append(now)
        delay = min(5 * len(p.restarts), 300)
        await asyncio.sleep(delay)
        if p.stopping or not (p.proc is proc):
            return
        await self.notify(p.uid, "🔄 البوت بتاعك وقع (كود %s)، بشغّله تاني..." % code)
        # re-enter start with the same file
        p.proc = None
        # path/label are kept on p
        path = os.path.join(config.USERS_DIR, str(p.uid), p.file)
        lang = "python" if p.file.endswith(".py") else "php"
        if os.path.exists(path):
            ok, msg = await self.start(p.uid, path, lang, p.file)
            if not ok:
                await self.notify(p.uid, "❌ مش قادر أعيد التشغيل: %s" % msg)

    def tail_log(self, uid, lines=30):
        lp = self.log_path(uid)
        if not os.path.exists(lp):
            return "مفيش سجلات لسه."
        with open(lp, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8000))
            data = f.read().decode("utf-8", "replace")
        out = "\n".join(data.splitlines()[-lines:]).strip()
        return out[-3500:] if out else "مفيش سجلات لسه."

    def truncate_log(self, uid):
        lp = self.log_path(uid)
        if os.path.exists(lp) and os.path.getsize(lp) > MAX_LOG:
            with open(lp, "rb") as f:
                f.seek(-MAX_LOG // 2, 2)
                tail = f.read()
            with open(lp, "wb") as f:
                f.write(tail)
