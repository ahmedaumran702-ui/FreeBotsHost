import json
import os
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

import config

# The command words are English: that is what the handlers match on and what a
# user can type. The reply-keyboard buttons show Arabic labels; Telegram sends
# the label text back as the message, so norm() maps every label onto its word
# and a press lands on exactly the same handler as typing the word.
BTN_MENU = "menu"
BTN_UPLOAD = "upload"
BTN_FILES = "files"
BTN_PRO = "pro"
BTN_GIFT = "gift"
BTN_INVITE = "invite"
BTN_ACCOUNT = "account"
BTN_PANEL = "panel"
BTN_TIPS = "tips"
BTN_SITES = "sites"
BTN_USEFUL = "useful"
BTN_CHANNELS = "channels"
BTN_AI = "ai"
BTN_NEWCHAT = "newchat"
BTN_BACK = "back"
BTN_CANCEL = "cancel"

# In the order a user meets them on the start panel.
MENU_WORDS = [BTN_UPLOAD, BTN_FILES, BTN_SITES, BTN_ACCOUNT,
              BTN_INVITE, BTN_GIFT, BTN_PRO, BTN_TIPS, BTN_USEFUL,
              BTN_CHANNELS]


# What the buttons show. The keyboard is Arabic; the words above are what the
# bot works with.
LBL_MENU = "القائمة الرئيسية"
LBL_UPLOAD = "رفع ملف"
LBL_FILES = "ملفاتي"
LBL_PRO = "اشتراك Pro"
LBL_GIFT = "الهدية اليومية"
LBL_INVITE = "رابط الدعوة"
LBL_ACCOUNT = "حسابي"
LBL_PANEL = "لوحة التحكم"
LBL_TIPS = "نصائح"
LBL_SITES = "مواقعي"
LBL_USEFUL = "بوتات مفيدة"
LBL_CHANNELS = "قنوات مفيدة"
LBL_AI = "اسأل الذكاء الاصطناعي"
LBL_NEWCHAT = "محادثة جديدة"
LBL_BACK = "رجوع"
LBL_CANCEL = "إلغاء"

# label or word -> command word
ALIASES = {
    LBL_MENU: BTN_MENU, BTN_MENU: BTN_MENU,
    LBL_UPLOAD: BTN_UPLOAD, BTN_UPLOAD: BTN_UPLOAD,
    LBL_FILES: BTN_FILES, BTN_FILES: BTN_FILES,
    LBL_SITES: BTN_SITES, BTN_SITES: BTN_SITES,
    LBL_ACCOUNT: BTN_ACCOUNT, BTN_ACCOUNT: BTN_ACCOUNT,
    LBL_INVITE: BTN_INVITE, BTN_INVITE: BTN_INVITE,
    LBL_GIFT: BTN_GIFT, BTN_GIFT: BTN_GIFT,
    LBL_PRO: BTN_PRO, BTN_PRO: BTN_PRO,
    LBL_TIPS: BTN_TIPS, BTN_TIPS: BTN_TIPS,
    LBL_USEFUL: BTN_USEFUL, BTN_USEFUL: BTN_USEFUL,
    LBL_CHANNELS: BTN_CHANNELS, BTN_CHANNELS: BTN_CHANNELS,
    LBL_PANEL: BTN_PANEL, BTN_PANEL: BTN_PANEL,
    LBL_AI: BTN_AI, BTN_AI: BTN_AI,
    LBL_NEWCHAT: BTN_NEWCHAT, BTN_NEWCHAT: BTN_NEWCHAT,
    LBL_BACK: BTN_BACK, BTN_BACK: BTN_BACK,
    LBL_CANCEL: BTN_CANCEL, "الغاء": BTN_CANCEL, BTN_CANCEL: BTN_CANCEL,
}
# lookup happens on lowercased text, and one label carries a capital letter
ALIASES = {k.lower(): v for k, v in ALIASES.items()}


def norm(text):
    """A button label or a typed word -> the command word.

    'ملفاتي', 'files', 'Files ', '/files', '/files@bot' all give 'files'.
    """
    t = (text or "").strip().lower()
    if t.startswith("/"):
        t = t[1:].strip().split("@", 1)[0].strip()
    return ALIASES.get(t, t)


def menu_hint(admin=False):
    """The Arabic line that lists the words a user can send."""
    words = list(MENU_WORDS)
    if admin:
        words.append(BTN_PANEL)
    return "أرسل كلمة من هذه:\n" + "  ".join(words)


_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


def parse_username(text):
    """'@MyBot', 'MyBot', 'https://t.me/MyBot' -> 'MyBot', else None."""
    t = (text or "").strip()
    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]+)", t)
    if m:
        t = m.group(1)
    t = t.lstrip("@").strip()
    return t if _USERNAME_RE.match(t) else None


def useful_text(bots, admin=False):
    """The useful-bots screen body. Arabic; only the command words are English."""
    if not bots:
        if admin:
            return ("لا توجد بوتات مضافة بعد.\n"
                    "اضغط «إضافة بوت» وأرسل معرف البوت التي تريد تضيفه.")
        return "لا يوجد بوتات مضافة الآن. عُد لاحقًا."
    if admin:
        return ("بوتات مفيدة\nالعدد: %d\n"
                "اضغط «حذف» لكي تشيل بوت، أو «إضافة بوت» لكي تزود واحد."
                % len(bots))
    return "بوتات مفيدة\nاضغط على أي بوت يفتحه."


def useful_kb(bots, admin=False):
    """One row per bot: the bot itself (a link that opens it), and delete for the owner."""
    rows = []
    for b in bots:
        uname = (b or {}).get("username")
        if not uname:
            continue
        title = (b.get("title") or ("@" + uname))[:40]
        row = [InlineKeyboardButton(title, url="https://t.me/%s" % uname)]
        if admin:
            row.append(InlineKeyboardButton("حذف", callback_data="us:del:%s" % uname))
        rows.append(row)
    if admin:
        rows.append([InlineKeyboardButton("إضافة بوت", callback_data="us:add")])
    return InlineKeyboardMarkup(rows) if rows else None


_LINK_RE = re.compile(r"(?:https?://)?(?:t|telegram)\.me/([A-Za-z0-9_+/-]+)",
                      re.I)


def parse_channel_link(text):
    """A channel link -> 'https://t.me/...'. Public names and invite links."""
    m = _LINK_RE.search(text or "")
    if not m:
        return None
    tail = m.group(1).strip("/")
    if tail.lower().startswith("joinchat/"):
        tail = "+" + tail[len("joinchat/"):]
    if tail.startswith("+"):
        h = tail[1:]
        return "https://t.me/+" + h if re.match(r"^[A-Za-z0-9_-]{8,64}$", h) else None
    return "https://t.me/" + tail if _USERNAME_RE.match(tail) else None


def channel_name(url):
    """'https://t.me/name' -> 'name'; an invite link -> None."""
    if not url:
        return None
    tail = url.rsplit("/", 1)[-1]
    return None if tail.startswith("+") else tail


def channels_text(chs, admin=False):
    """The useful-channels screen body. Arabic; only command words are English."""
    if not chs:
        if admin:
            return ("لا توجد قنوات مضافة بعد.\n"
                    "اضغط «إضافة قناة» وأرسل رابط القناة.")
        return "لا يوجد قنوات مضافة الآن. عُد لاحقًا."
    if admin:
        return ("قنوات مفيدة\nالعدد: %d\n"
                "اضغط «حذف» لكي تشيل قناة، أو «إضافة قناة» لكي تزود واحدة."
                % len(chs))
    return "قنوات مفيدة\nاضغط على أي قناة تفتحها."


def channels_kb(chs, admin=False):
    """One row per channel: the channel itself (a link that opens it), and delete."""
    rows = []
    for c in chs:
        url = (c or {}).get("url")
        if not url:
            continue
        title = (c.get("title") or url)[:40]
        row = [InlineKeyboardButton(title, url=url)]
        if admin:
            row.append(InlineKeyboardButton(
                "حذف", callback_data="uc:del:%s" % (c.get("cid") or 0)))
        rows.append(row)
    if admin:
        rows.append([InlineKeyboardButton("إضافة قناة", callback_data="uc:add")])
    return InlineKeyboardMarkup(rows) if rows else None


def ai_kb():
    """Keyboard while talking to the assistant."""
    return ReplyKeyboardMarkup([[LBL_NEWCHAT, LBL_BACK]], resize_keyboard=True)


def section_kb():
    """Minimal keyboard while inside a section: menu and back."""
    return ReplyKeyboardMarkup([[LBL_MENU, LBL_BACK]], resize_keyboard=True)


def main_menu(admin=False):
    """Every main button on screen at once: four rows, nothing hidden."""
    rows = [
        [LBL_UPLOAD, LBL_FILES, LBL_SITES],
        [LBL_PRO, LBL_ACCOUNT, LBL_GIFT],
        [LBL_AI, LBL_TIPS, LBL_INVITE],
        [LBL_USEFUL, LBL_CHANNELS],
    ]
    if admin:
        rows.append([LBL_PANEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True,
                               input_field_placeholder="اختر من الأزرار")


def fmt_size(n):
    n = int(n or 0)
    if n >= 1048576:
        return "%.1f ميجا" % (n / 1048576.0)
    if n >= 1024:
        return "%.0f كيلو" % (n / 1024.0)
    return "%d بايت" % n


def count_path(uid, fname):
    return os.path.join(user_dir(uid), ".count_%s.json" % fname.replace("/", "_"))


def counts(uid, fname):
    """Users, users this month and messages, as counted inside the bot."""
    try:
        with open(count_path(uid, fname), "r") as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            return None
        return {"users": len(d.get("ids") or []),
                "month": len(d.get("month_ids") or []),
                "msgs": int(d.get("msgs") or 0)}
    except Exception:
        return None


_AR_DIGITS = str.maketrans("0123456789", "\u0660\u0661\u0662\u0663\u0664"
                               "\u0665\u0666\u0667\u0668\u0669")


def ar_num(n):
    """12345 -> ١٢,٣٤٥: Arabic-Indic digits, comma thousands separator."""
    try:
        return "{:,}".format(int(n)).translate(_AR_DIGITS)
    except (TypeError, ValueError):
        return "\u0660"


def users_primary(uid, fname, meta=None):
    """«٢٦١,٥٨٧ مستخدمًا شهريًا» - manual value first, else the counter.

    Returns (text, is_manual).
    """
    meta = meta or {}
    manual = meta.get("users_manual")
    if manual is not None:
        try:
            return "%s مستخدمًا شهريًا" % ar_num(int(manual)), True
        except (TypeError, ValueError):
            pass
    c = counts(uid, fname) or {}
    saved = meta.get("counts") or {}
    try:
        month = max(int(c.get("month") or 0), int(saved.get("m") or 0))
    except (TypeError, ValueError):
        month = 0
    return "%s مستخدمًا شهريًا" % ar_num(month), False


def users_secondary(uid, fname, meta=None):
    """The quieter second line: total users and messages, or ""."""
    meta = meta or {}
    if meta.get("users_manual") is not None:
        return "هذا العدد أنت الذي حددته بنفسك."
    c = counts(uid, fname) or {}
    saved = meta.get("counts") or {}
    try:
        users = max(int(c.get("users") or 0), int(saved.get("u") or 0))
        msgs = max(int(c.get("msgs") or 0), int(saved.get("msgs") or 0))
    except (TypeError, ValueError):
        return ""
    if not users and not msgs:
        return ""
    return "الإجمالي: {:,} مستخدم — {:,} رسالة".format(users, msgs).translate(
        _AR_DIGITS)


def counts_text(uid, fname, meta=None):
    """«المستخدمين: 1,240 — الشهر هذا: 310 — الرسائل: 8,900» or "" when empty."""
    c = counts(uid, fname) or {}
    saved = (meta or {}).get("counts") or {}
    try:
        users = max(int(c.get("users") or 0), int(saved.get("u") or 0))
        month = max(int(c.get("month") or 0), int(saved.get("m") or 0))
        msgs = max(int(c.get("msgs") or 0), int(saved.get("msgs") or 0))
    except (TypeError, ValueError):
        return ""
    if not users and not msgs:
        return ""
    return "المستخدمين: {:,} — هذا الشهر: {:,} — الرسائل: {:,}".format(
        users, month, msgs)


def files_kb(u, runner, uid):
    rows = []
    for i, f in enumerate(u.get("files", [])):
        state = "يعمل" if runner.is_running(uid, f["name"]) else "متوقف"
        label = "%s [%s]" % (f["name"], state)
        rows.append([InlineKeyboardButton(label, callback_data="f:open:%d" % i)])
    return InlineKeyboardMarkup(rows) if rows else None


def file_kb(idx, running, manual_users=False):
    rows = []
    if running:
        rows.append([InlineKeyboardButton("إيقاف", callback_data="f:stop:%d" % idx),
                     InlineKeyboardButton("إعادة تشغيل", callback_data="f:restart:%d" % idx)])
    else:
        rows.append([InlineKeyboardButton("تشغيل", callback_data="f:run:%d" % idx)])
    rows.append([InlineKeyboardButton("السجلات", callback_data="f:logs:%d" % idx),
                 InlineKeyboardButton("فحص الأخطاء", callback_data="f:check:%d" % idx)])
    rows.append([InlineKeyboardButton("متغيرات البيئة", callback_data="f:env:%d" % idx),
                 InlineKeyboardButton("الجدولة", callback_data="f:sched:%d" % idx)])
    rows.append([InlineKeyboardButton("النسخ الاحتياطية", callback_data="f:vers:%d" % idx)])
    rows.append([InlineKeyboardButton("تحميل نسخة", callback_data="f:dl:%d" % idx)])
    rows.append([InlineKeyboardButton("فحص بالذكاء الاصطناعي",
                                      callback_data="f:aicheck:%d" % idx),
                 InlineKeyboardButton("إصلاح", callback_data="f:aifix:%d" % idx)])
    rows.append([InlineKeyboardButton("تغيير التوكن", callback_data="f:token:%d" % idx)])
    rows.append([InlineKeyboardButton("حذف الملف", callback_data="f:del:%d" % idx)])
    rows.append([InlineKeyboardButton("رجوع", callback_data="f:back")])
    return InlineKeyboardMarkup(rows)


def mask_value(v):
    """Show just enough of a secret to recognise it, never the whole thing."""
    v = str(v or "")
    if len(v) <= 6:
        return "***"
    return v[:3] + "***" + v[-2:]


async def backup_file(bot, db, uid, u, meta):
    """Send one bot file back to its owner's chat and remember it as a version."""
    import time as _t
    path = os.path.join(user_dir(uid), meta["name"])
    if not os.path.exists(path):
        return False
    try:
        with open(path, "rb") as fh:
            msg = await bot.send_document(
                uid, fh, filename=meta["name"],
                caption="نسخة احتياطية: %s" % meta["name"],
                disable_notification=True)
    except Exception as e:
        print("[backup] %s/%s failed: %r" % (uid, meta["name"], e), flush=True)
        return False
    fid = getattr(getattr(msg, "document", None), "file_id", None)
    if not fid:
        return False
    vs = meta.setdefault("versions", [])
    vs.append({"d": _t.strftime("%Y-%m-%d %H:%M"), "fid": fid})
    del vs[:-7]
    meta["backup_day"] = _t.strftime("%Y-%m-%d")
    db.mark()
    return True


def user_dir(uid):
    d = os.path.join(config.USERS_DIR, str(uid))
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


async def download_file(bot, uid, file_id, fname, dest=None):
    d = user_dir(uid)
    path = dest or os.path.join(d, fname)
    f = await bot.get_file(file_id)
    data = bytes(await f.download_as_bytearray())
    with open(path, "wb") as w:
        w.write(data)
    os.chmod(path, 0o644)
    return path


async def fetch_url(url, max_bytes=4 * 1024 * 1024, timeout=30):
    """Bytes from a public URL, capped. Raises on network or size problems."""
    import aiohttp
    headers = {"User-Agent": "UltraHost/1.0"}
    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)) as sess:
        async with sess.get(url, headers=headers) as r:
            if r.status != 200:
                raise OSError("http %s" % r.status)
            buf = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                buf += chunk
                if len(buf) > max_bytes:
                    raise OSError("too big")
    return bytes(buf)


async def ensure_files(bot, uid, u):
    """Re-download any files missing from local disk (after a restart)."""
    d = user_dir(uid)
    import zipfile
    for meta in u.get("files", []):
        path = os.path.join(d, meta["name"])
        if not os.path.exists(path):
            try:
                member = meta.get("zip_member")
                if member:
                    tmp = os.path.join(d, ".restore-%s.zip" % os.getpid())
                    await download_file(bot, uid, meta["file_id"], ".restore.zip",
                                        dest=tmp)
                    with zipfile.ZipFile(tmp) as z:
                        data = z.read(member)
                    with open(path, "wb") as w:
                        w.write(data)
                    os.chmod(path, 0o644)
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                elif meta.get("gh_url") and meta.get("name"):
                    data = await fetch_url(meta["gh_url"], GH_RESTORE_BYTES)
                    with open(path, "wb") as w:
                        w.write(data)
                    os.chmod(path, 0o644)
                else:
                    await download_file(bot, uid, meta["file_id"], meta["name"])
            except Exception as e:
                print("[files] restore failed %s/%s: %r" % (uid, meta["name"], e), flush=True)


GH_RESTORE_BYTES = 4 * 1024 * 1024


def lang_of(fname):
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    return config.LANGS.get(ext)


async def missing_channels(bot, db, uid):
    missing = []
    for e in db.state["settings"].get("forced_channels", []):
        ch_id = e.get("id") if isinstance(e, dict) else e
        try:
            m = await bot.get_chat_member(ch_id, uid)
            if m.status in ("left", "kicked"):
                missing.append(e)
        except Exception:
            pass
    return missing


def join_kb(channels):
    rows = []
    for e in channels:
        if isinstance(e, dict):
            title, url = e.get("title") or "القناة", e.get("url")
        else:
            title, url = str(e), "https://t.me/%s" % str(e).lstrip("@")
        rows.append([InlineKeyboardButton("اشترك في %s" % title, url=url)])
    rows.append([InlineKeyboardButton("اشتركت، تأكد", callback_data="sub:check")])
    return InlineKeyboardMarkup(rows)


def fmt_site_plan(db, u):
    if db.site_active(u):
        days = max(0, int((u["site_until"] - time.time()) / 86400))
        return "Pro مواقع (متبقٍ %d يوم)" % days
    return "مجاني (موقع واحد)"


def fmt_plan(db, u):
    if db.pro_active(u):
        days = max(0, int((u["pro_until"] - time.time()) / 86400))
        return "Pro %s (متبقٍ %d يوم)" % (config.LANG_LABEL.get(u.get("pro_lang"), ""), days)
    return "الخطة المجانية"
