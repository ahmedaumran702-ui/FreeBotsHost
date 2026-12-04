"""Static safety scan for everything a user uploads.

Runs before a file is stored or started. Anything that matches a malicious
pattern is rejected, the account is banned and the owner gets the file.
This is a gate, not a sandbox: it catches known hostile code, not intent.
"""
import base64
import binascii
import io
import re
import zipfile

# Rules are split by language so a Python bot is never judged by PHP rules.
# Kept narrow: a false positive bans an innocent user, so anything ambiguous
# (reading its own token from the environment, normal subprocess use without a
# shell, backticks in a docstring) is left out on purpose.
COMMON_BAD = [
    # crypto miners
    (r"stratum\+tcp|xmrig|cryptonight|coinhive|minergate|nicehash", "تعدين عملات"),
    # destroying the machine or other users
    (r"shutil\.rmtree\s*\(\s*['\"]/", "مسح ملفات السيرفر"),
    (r"rm\s+-rf\s+/(\s|$|\*)", "مسح ملفات السيرفر"),
    (r"while\s+True\s*:\s*(os\.)?fork\s*\(", "fork bomb"),
    (r"os\.(kill|killpg)\s*\(", "قتل عمليات"),
    (r"pkill\s+-9|killall\s+-9", "قتل عمليات"),
    # stealing secrets
    (r"/etc/passwd|/etc/shadow", "قراءة ملفات أسرار النظام"),
    (r"\.ssh/id_(rsa|ed25519)|\.aws/credentials", "قراءة مفاتيح SSH أو AWS"),
    (r"open\s*\(\s*['\"][^'\"]*\.env['\"]", "قراءة ملف .env"),
    # exfiltration
    (r"api\.telegram\.org/bot\d+:[A-Za-z0-9_-]+/sendDocument", "تسريب ملفات لتليجرام"),
    (r"webhook\.site|pastebin\.com|discord(app)?\.com/api/webhooks|ngrok\.io", "قناة تسريب بيانات"),
    # native code and runtime installs
    (r"ctypes\.(CDLL|cdll|windll)|cffi\.FFI", "تحميل كود أصلي (native)"),
    (r"\bpip\s+install\b|\bapt(-get)?\s+install\b", "تثبيت حزم وقت التشغيل"),
    (r"(curl|wget)[^\n]{0,200}\|\s*(ba|z|k)?sh\b", "تحميل وتشغيل كود من الإنترنت"),
]

# Malware on its own: these are banned outright.
PY_MALWARE = [
    # a loader: decoding or downloading code and running it
    (r"(eval|exec)\s*\([^\n]{0,400}(b64decode|base64|requests\.|urlopen|urllib|socket)", "تحميل كود وتشغيله"),
    (r"(b64decode|base64\.b64decode)[^\n]{0,200}(eval|exec)\s*\(", "كود مشفّر بيتنفذ"),
    (r"os\.system\s*\([^\n]{0,200}(rm\s+-rf|curl|wget|chmod \+x|/dev/tcp)", "تنفيذ أوامر تخريبية"),
    (r"\b__import__\s*\([^\n]{0,120}(b64|requests|urllib)", "استيراد كود من الإنترنت"),
]

# Dangerous but ordinary-looking: rejected, not a ban, so a real bot can fix it.
PY_RISKY = [
    (r"\beval\s*\(", "تنفيذ كود ديناميكي (eval)"),
    (r"\bexec\s*\(", "تنفيذ كود ديناميكي (exec)"),
    (r"\b__import__\s*\(", "استيراد موديول ديناميكي"),
    (r"\bimportlib\.import_module\s*\(", "استيراد موديول ديناميكي"),
    (r"\bcompile\s*\(", "تجميع كود ديناميكي"),
    (r"os\.system\s*\(", "تنفيذ أوامر نظام (os.system)"),
    (r"os\.popen\s*\(", "تنفيذ أوامر نظام (os.popen)"),
    (r"pty\.spawn\s*\(", "فتح شل تفاعلي"),
    (r"shell\s*=\s*True", "تنفيذ أوامر شل"),
    (r"\bdup2\s*\(", "شل عكسي محتمل (dup2)"),
    (r"\bsocket\s*\([^)]*\)[^\n]*connect\s*\(\s*\(\s*['\"][\d.]+['\"]", "اتصال شبكي مباشر"),
]

PHP_MALWARE = [
    (r"\b(eval|assert|create_function)\s*\(", "تنفيذ كود ديناميكي (PHP)"),
    (r"\b(system|exec|shell_exec|passthru|popen|proc_open|pcntl_exec)\s*\(", "تنفيذ أوامر نظام (PHP)"),
    (r"`[^`\n]{1,200}`", "تنفيذ أوامر بين backticks"),
    (r"include(_once)?\s*\(?\s*['\"]https?://", "include من الإنترنت"),
    (r"base64_decode\s*\(", "كود مشفّر (PHP)"),
    (r"\$_(GET|POST|REQUEST|COOKIE)\s*\[[^\]]*\]\s*\(", "تنفيذ مدخلات المستخدم مباشرة"),
    (r"<\?php[^>]*\b(eval|system|shell_exec)\b", "PHP خطير داخل صفحة"),
]

# Files we look inside when a whole site is uploaded.
SCAN_EXT = (".py", ".php", ".phtml", ".js", ".html", ".htm", ".json",
            ".txt", ".sh", ".htaccess", ".pl", ".rb")

BINARY_MAGIC = (b"\x7fELF", b"MZ", b"\xca\xfe\xba\xbe")

MAX_TEXT = 2 * 1024 * 1024


def _decode(data):
    for enc in ("utf-8", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _b64_blobs(text):
    """Pull long base64 runs out so encoded payloads get scanned too."""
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


def _rules_for(name):
    """(ban_rules, reject_rules) for this file type."""
    low = (name or "").lower()
    if low.endswith((".php", ".phtml")):
        return COMMON_BAD + PHP_MALWARE, []
    if low.endswith((".js", ".html", ".htm")):
        return COMMON_BAD, []
    return COMMON_BAD + PY_MALWARE, PY_RISKY


def scan_text(text, name="", depth=0):
    """('ban'|'reject'|'', reason) for this text."""
    if not text:
        return "", ""
    ban_rules, reject_rules = _rules_for(name)
    for pat, reason in ban_rules:
        if re.search(pat, text, re.I):
            return "ban", reason
    for pat, reason in reject_rules:
        if re.search(pat, text, re.I):
            return "reject", reason
    if depth == 0:
        for blob in _b64_blobs(text)[:5]:
            verdict, reason = scan_text(blob, name, depth + 1)
            if verdict:
                return "ban", "كود مشفّر: " + reason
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
                low = info.filename.lower()
                if not low.endswith(SCAN_EXT):
                    continue
                with z.open(info) as fh:
                    data = fh.read(MAX_TEXT)
                verdict, reason = scan_bytes(data, info.filename)
                if verdict:
                    return verdict, reason, info.filename
    except (zipfile.BadZipFile, OSError, RuntimeError):
        return "", "", ""
    return "", "", ""
