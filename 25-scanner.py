"""Static safety scan for everything a user uploads.

Runs before a file is stored or started, and answers one question: is this file
genuinely malicious? Two verdicts come out of here:

  "ban"     real malware: a loader that runs decoded or downloaded code, a
            reverse shell, a miner, a destructive command, a web shell.
  "reject"  the file is not stored, but the account is not touched: it only uses
            a dangerous API in a way ordinary code also does (os.system,
            eval, shell=True, pty.spawn, reading the server's secret files).
            The user is told to take it out and upload again.

A normal bot - requests, threading, a hard-coded token, reading its own config,
writing files, calling an API, running ffmpeg through subprocess - must come
out of here with no verdict at all. So Python is judged by its syntax tree,
by what the code actually calls, never by a word that happens to sit in a
string or a comment. PHP and JS/HTML are judged by narrow pattern rules, and
only for their own file types.

This is a gate, not a sandbox: it catches known hostile code, not intent.
"""
import ast
import base64
import binascii
import io
import re
import zipfile

MAX_TEXT = 2 * 1024 * 1024
BINARY_MAGIC = (b"\x7fELF", b"MZ", b"\xca\xfe\xba\xbe")

# A real mining pool address: scheme, host, port.
_POOL = re.compile(r"stratum\+(tcp|ssl)://[A-Za-z0-9._-]+:\d{2,5}", re.I)
_POOL2 = re.compile(r"stratum2\+tcp://[A-Za-z0-9._-]+:\d{2,5}", re.I)
# Commands that destroy the machine.
_DESTRUCTIVE = re.compile(
    r"(rm\s+-[rf]{1,2}\s+/(\s|$|\*)|mkfs|dd\s+if=/dev/[a-z]|"
    r"chmod\s+-R\s+777\s+/|shutdown\s|poweroff\b|halt\b|"
    r">\s*/dev/sd[a-z]|:\(\)\s*\{)", re.I)
# Downloading something and piping it straight into a shell.
_DL_EXEC = re.compile(r"(curl|wget)\s+[^\n|]{0,200}\|\s*(ba|z|k|da)?sh\b", re.I)
# A shell handed back over a socket.
_REVSHELL = re.compile(
    r"(/dev/tcp/[A-Za-z0-9.-]+/\d+|nc\s+-e\s+/bin/(ba)?sh\s+[A-Za-z0-9.-]+|"
    r"bash\s+-i\s+>&\s*/dev/tcp/)", re.I)
# The server's own secrets, as an actual path.
_SENSITIVE = re.compile(
    r"(/etc/shadow|/etc/passwd|/root/\.ssh|\.ssh/id_(rsa|ed25519|ecdsa|dsa)|"
    r"\.aws/credentials|\.bash_history)", re.I)
# The host's own files and the platform's secrets. A user bot has no business
# anywhere near these: the bot's state file holds every user and every token,
# and /tmp/hostbot is where every other user's files live.
_HOST_PATHS = re.compile(
    r"(/tmp/hostbot|/app/state\.json|/app/users/|"
    r"/proc/(\d+|self)/environ|/proc/(\d+|self)/cmdline|/etc/secrets|"
    r"\.vault|/tmp/run_|/tmp/hostbot/users/\d{6,}|"
    r"/tmp/run_[A-Za-z0-9_.-]+\.log)", re.I)
# Environment names that belong to the platform, not to the user's bot.
# BOT_TOKEN is deliberately absent: the runner hands each user bot its own
# token under that name, and reading it is normal.
_HOST_ENV = {"BACKUP_CHAT_ID", "CLOUDFLARE_API_TOKEN",
             "CLOUDFLARE_ACCOUNT_ID", "SETUP_SECRET", "OWNER_IDS",
             "SITE_BASE_URL", "RENDER_EXTERNAL_URL", "RAILWAY_PUBLIC_DOMAIN",
             "DATABASE_URL", "RAILWAY_ENVIRONMENT"}
# Process inspection, which is how one bot reads another's command line/token.
_PROC_SNOOP = re.compile(r"(ps\s+(-[a-z]+\s+)*(aux|ax|ef|e)|pgrep\s+-a|/proc/\d+)", re.I)

# The server's own network: a user bot has no business talking to loopback,
# link-local or private ranges, which is how one bot reaches the host's own
# services.
_INTERNAL = re.compile(
    r"https?://(127\.|localhost|0\.0\.0\.0|\[::1\]|169\.254\.|10\.|"
    r"192\.168\.|172\.(1[6-9]|2\d|3[01])\.)", re.I)

# Throwaway drop boxes used to ship stolen data out.
_EXFIL = re.compile(r"(webhook\.site|pastebin\.com/raw|discord(app)?\.com/api/webhooks)", re.I)

_DECODERS = {"b64decode", "decodebytes", "urlsafe_b64decode", "fromhex",
             "unhexlify", "decompress", "a85decode", "b85decode", "loads"}
_SHELL_APIS = {"os.system", "os.popen", "os.execv", "os.execve", "os.execl",
               "os.execlp", "os.spawnv", "os.spawnl"}
_PHP_BAN = [
    (r"\b(system|shell_exec|passthru|proc_open|pcntl_exec)\s*\(\s*\$_(GET|POST|REQUEST|COOKIE)",
     "تنفيذ مدخلات المستخدم على السيرفر"),
    (r"\beval\s*\(\s*(\$_(GET|POST|REQUEST|COOKIE)|base64_decode|gzinflate|str_rot13)",
     "كود مشفّر بيتنفذ"),
    (r"`[^`\n]{1,200}`", "تنفيذ أوامر بين backticks"),
    (r"include(_once)?\s*\(?\s*['\"]https?://", "include من الإنترنت"),
    (r"\bassert\s*\(\s*\$_(GET|POST|REQUEST|COOKIE)", "تنفيذ مدخلات المستخدم"),
    (r"\b(preg_replace)\s*\([^)]*['\"]/e['\"]", "تنفيذ كود (preg_replace /e)"),
]
_PHP_REJECT = [
    (r"\b(system|exec|shell_exec|passthru|popen|proc_open)\s*\(", "تنفيذ أوامر نظام (PHP)"),
    (r"\b(eval|create_function)\s*\(", "تنفيذ كود ديناميكي (PHP)"),
    (r"base64_decode\s*\(", "كود مشفّر (PHP)"),
]
_JS_BAN = [
    (r"eval\s*\(\s*(atob|unescape|decodeURIComponent)\s*\(", "كود مشفّر بيتنفذ"),
    (r"new\s+Function\s*\(\s*(atob|unescape)\s*\(", "كود مشفّر بيتنفذ"),
]

# Files we look inside when a whole site is uploaded.
SCAN_EXT = (".py", ".php", ".phtml", ".js", ".html", ".htm", ".json",
            ".txt", ".sh", ".htaccess", ".pl", ".rb")


def _decode(data):
    for enc in ("utf-8", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _call_name(node):
    """Dotted name of a call target: os.system, requests.get, ..."""
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _const_str(node):
    """The literal string of an argument, or ''."""
    for arg in list(node.args) + [kw.value for kw in node.keywords]:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
    return ""


def _dynamic_payload(node):
    """True when an expression pulls code from a decoder or from the network."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            tail = _call_name(sub.func).rsplit(".", 1)[-1]
            if tail in _DECODERS or tail in ("get", "post", "urlopen", "request", "urlretrieve"):
                return True
        if isinstance(sub, ast.Attribute) and sub.attr in ("text", "content"):
            return True
    return False


def _cmd_verdict(cmd):
    """(verdict, reason) for a command string that is about to be executed."""
    if not cmd:
        return "", ""
    if _DESTRUCTIVE.search(cmd):
        return "ban", "تنفيذ أوامر تخريبية"
    if _DL_EXEC.search(cmd):
        return "ban", "تحميل وتشغيل كود من الإنترنت"
    if _REVSHELL.search(cmd):
        return "ban", "شل عكسي"
    if _POOL.search(cmd) or _POOL2.search(cmd):
        return "ban", "تعدين عملات"
    if _EXFIL.search(cmd):
        return "reject", "قناة تسريب بيانات"
    return "", ""


def _literal_verdict(value):
    """(verdict, reason) for one string literal, only for payload-shaped text.

    Deliberately narrow: a word like "mkfs" inside a keyword list or a message
    is not evidence of anything. Only a real pool address, a real reverse-shell
    one-liner or a throwaway drop box counts here.
    """
    if not value or len(value) > 4000:
        return "", ""
    if _POOL.search(value) or _POOL2.search(value):
        return "ban", "تعدين عملات"
    if _REVSHELL.search(value):
        return "ban", "شل عكسي"
    if _EXFIL.search(value):
        return "reject", "قناة تسريب بيانات"
    if _INTERNAL.search(value):
        return "reject", "الوصول لشبكة السيرفر الداخلية"
    return "", ""


def _judge_python(text):
    """(verdict, reason) for Python source, from its syntax tree only."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        # Not parseable as Python: the syntax check that runs next owns that
        # answer, and guessing from raw text is what produced false positives.
        return "", ""
    reject = ""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        full = _call_name(node.func)
        tail = full.rsplit(".", 1)[-1]
        if full in ("exec", "eval"):
            arg = node.args[0] if node.args else None
            if arg is not None and _dynamic_payload(arg):
                return "ban", "تحميل كود وتشغيله"
            reject = reject or "تنفيذ كود ديناميكي (%s)" % full
        elif full in _SHELL_APIS or full.startswith("subprocess."):
            cmd = _const_str(node)
            verdict, reason = _cmd_verdict(cmd)
            if verdict == "ban":
                return verdict, reason
            if verdict == "reject":
                reject = reject or reason
            if full in _SHELL_APIS or any(
                    kw.arg == "shell" and getattr(kw.value, "value", False) is True
                    for kw in node.keywords):
                reject = reject or "تنفيذ أوامر نظام (%s)" % full
        elif full == "pty.spawn":
            reject = reject or "فتح شل تفاعلي"
        elif tail == "dup2":
            return "ban", "شل عكسي"
        elif full in ("open", "io.open", "codecs.open"):
            if _SENSITIVE.search(_const_str(node)):
                reject = reject or "قراءة ملفات أسرار النظام"
        elif full in ("__import__", "importlib.import_module"):
            reject = reject or "استيراد موديول ديناميكي"
        elif full in ("os.kill", "os.killpg"):
            reject = reject or "قتل عمليات"
        elif full in ("os.getenv", "os.environ.get", "os.environ.setdefault"):
            key = _const_str(node)
            if key in _HOST_ENV:
                reject = reject or "قراءة أسرار السيرفر (%s)" % key
        elif full in ("os.environ.copy", "dict"):
            arg = node.args[0] if node.args else None
            if full == "os.environ.copy" or (
                    full == "dict" and arg is not None
                    and isinstance(arg, ast.Attribute)
                    and arg.attr == "environ"):
                reject = reject or "قراءة كل متغيرات البيئة"
        elif full in ("os.listdir", "os.scandir", "glob.glob", "os.walk"):
            arg = _const_str(node)
            if arg and _HOST_PATHS.search(arg):
                reject = reject or "تصفح ملفات السيرفر"
        elif full in ("shutil.copy", "shutil.copy2", "shutil.copyfile",
                      "shutil.move", "os.rename", "os.link"):
            args = [_const_str(node)]
            if any(a and _HOST_PATHS.search(a) for a in args):
                reject = reject or "نسخ ملفات السيرفر"
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _HOST_PATHS.search(node.value):
                reject = reject or "محاولة وصول لملفات السيرفر"
            elif node.value.strip() in _HOST_ENV:
                reject = reject or "محاولة قراءة أسرار السيرفر"
            verdict, reason = _literal_verdict(node.value)
            if verdict == "ban":
                return verdict, reason
            if verdict == "reject":
                reject = reject or reason
    if reject:
        return "reject", reject
    return "", ""


def _judge_php(text):
    for pat, reason in _PHP_BAN:
        if re.search(pat, text, re.I):
            return "ban", reason
    for pat, reason in _PHP_REJECT:
        if re.search(pat, text, re.I):
            return "reject", reason
    return "", ""


def _judge_js(text):
    for pat, reason in _JS_BAN:
        if re.search(pat, text, re.I):
            return "ban", reason
    verdict, reason = _literal_verdict(text[:4000])
    return verdict, reason


def _text_verdict(text):
    """Last pass over raw text: only payload-shaped strings count here.

    Used for files that are not Python/PHP/JS (a config or a .txt) and for
    Python that does not parse, where the syntax tree cannot be used.
    """
    if not text:
        return "", ""
    if _POOL.search(text) or _POOL2.search(text):
        return "ban", "تعدين عملات"
    if _REVSHELL.search(text):
        return "ban", "شل عكسي"
    if _EXFIL.search(text):
        return "reject", "قناة تسريب بيانات"
    if _HOST_PATHS.search(text):
        return "reject", "محاولة وصول لملفات السيرفر"
    if _PROC_SNOOP.search(text):
        return "reject", "تصفح عمليات السيرفر"
    if _INTERNAL.search(text):
        return "reject", "الوصول لشبكة السيرفر الداخلية"
    for name in _HOST_ENV:
        if re.search(r"(environ|getenv|\$_ENV|\$_SERVER)[^\n]{0,40}%s" % name, text):
            return "reject", "محاولة قراءة أسرار السيرفر (%s)" % name
    return "", ""


def _b64_blobs(text):
    """Decode long base64 runs so an encoded payload is judged on its content."""
    out = []
    for m in re.finditer(r"[A-Za-z0-9+/]{80,}={0,2}", text):
        try:
            raw = base64.b64decode(m.group(0) + "==", validate=False)
        except (binascii.Error, ValueError):
            continue
        dec = _decode(raw)
        if dec and sum(c.isprintable() for c in dec) > len(dec) * 0.8:
            out.append(dec)
    return out


def scan_text(text, name="", depth=0):
    """('ban'|'reject'|'', reason) for this text."""
    if not text:
        return "", ""
    low = (name or "").lower()
    if low.endswith(".py"):
        verdict, reason = _judge_python(text)
    elif low.endswith((".php", ".phtml")):
        verdict, reason = _judge_php(text)
    elif low.endswith((".js", ".html", ".htm")):
        verdict, reason = _judge_js(text)
    else:
        verdict, reason = _judge_python(text)
        if not verdict:
            verdict, reason = _judge_php(text)
    if not verdict:
        verdict, reason = _text_verdict(text)
    if verdict:
        return verdict, reason
    if depth == 0:
        for blob in _b64_blobs(text)[:5]:
            inner, why = scan_text(blob, name, depth + 1)
            if inner:
                return "ban", "كود مشفّر: " + why
    return "", ""


def scan_bytes(data, name=""):
    if data[:4] in BINARY_MAGIC:
        return "ban", "ملف تنفيذي (binary) مرفوع ككود"
    if len(data) > MAX_TEXT:
        data = data[:MAX_TEXT]
    return scan_text(_decode(data), name)


def scan_file(path, name=""):
    """(verdict, reason) for one uploaded file."""
    try:
        with io.open(path, "rb") as fh:
            data = fh.read(MAX_TEXT + 1)
    except OSError as e:
        return "reject", "قراءة الملف فشلت: %r" % e
    return scan_bytes(data, name)


def scan_zip(path):
    """(verdict, reason, member) for a zipped site: every text member is checked."""
    try:
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if info.is_dir() or info.file_size > MAX_TEXT:
                    continue
                if not info.filename.lower().endswith(SCAN_EXT):
                    continue
                with z.open(info) as fh:
                    data = fh.read(MAX_TEXT)
                verdict, reason = scan_bytes(data, info.filename)
                if verdict:
                    return verdict, reason, info.filename
    except (zipfile.BadZipFile, OSError, RuntimeError):
        return "", "", ""
    return "", "", ""
