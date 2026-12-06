import json
import os
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

import config

# Navigation is English command words: the user can type any of them at any
# time, and the keyboards carry the same words as buttons.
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
BTN_BACK = "back"
BTN_CANCEL = "cancel"

# In the order a user meets them on the start panel.
MENU_WORDS = [BTN_UPLOAD, BTN_FILES, BTN_SITES, BTN_ACCOUNT,
              BTN_INVITE, BTN_GIFT, BTN_PRO, BTN_TIPS, BTN_USEFUL,
              BTN_CHANNELS]


# Old Arabic button labels that are still sitting on users' keyboards keep
# working while the bot itself only ever sends English words.
LEGACY = {
    "رفع ملف": BTN_UPLOAD,
    "ملفاتي": BTN_FILES,
    "اشتراك pro": BTN_PRO,
    "الهدية اليومية": BTN_GIFT,
    "رابط الدعوة": BTN_INVITE,
    "حسابي": BTN_ACCOUNT,
    "لوحة التحكم": BTN_PANEL,
    "نصائح": BTN_TIPS,
    "مواقعي": BTN_SITES,
    "رجوع": BTN_BACK,
}


def norm(text):
    """A typed word -> its command word: 'Menu ', '/menu', '/menu@bot'."""
    t = (text or "").strip().lower()
    if t.startswith("/"):
        t = t[1:].strip().split("@", 1)[0].strip()
    return LEGACY.get(t, t)


def menu_hint(admin=False):
    """The Arabic line that lists the words a user can send."""
    words = list(MENU_WORDS)
    if admin:
        words.append(BTN_PANEL)
    return "ابعت كلمة من دول:\n" + "  ".join(words)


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
            return ("مفيش بوتات مضافة لسه.\n"
                    "دوس «إضافة بوت» وابعت يوزر البوت اللي عايز تضيفه.")
        return "مفيش بوتات مضافة دلوقتي. تعالى تاني بعدين."
    if admin:
        return ("بوتات مفيدة\nالعدد: %d\n"
                "دوس «حذف» عشان تشيل بوت، أو «إضافة بوت» عشان تزود واحد."
                % len(bots))
    return "بوتات مفيدة\nدوس على أي بوت يفتحه."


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
            return ("مفيش قنوات مضافة لسه.\n"
                    "دوس «إضافة قناة» وابعت لينك القناة.")
        return "مفيش قنوات مضافة دلوقتي. تعالى تاني بعدين."
    if admin:
        return ("قنوات مفيدة\nالعدد: %d\n"
                "دوس «حذف» عشان تشيل قناة، أو «إضافة قناة» عشان تزود واحدة."
                % len(chs))
    return "قنوات مفيدة\nدوس على أي قناة تفتحها."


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


def section_kb():
    """Minimal keyboard while inside a section: menu and back."""
    return ReplyKeyboardMarkup([[BTN_MENU, BTN_BACK]], resize_keyboard=True)


def main_menu(admin=False):
    rows = [
        [BTN_UPLOAD, BTN_FILES],
        [BTN_ACCOUNT, BTN_INVITE],
        [BTN_SITES, BTN_PRO],
        [BTN_GIFT, BTN_TIPS],
        [BTN_USEFUL, BTN_CHANNELS],
    ]
    if admin:
        rows.append([BTN_PANEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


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
        return "العدد ده انت اللي محدده بنفسك."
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
    """«المستخدمين: 1,240 — الشهر ده: 310 — الرسائل: 8,900» or "" when empty."""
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
    return "المستخدمين: {:,} — الشهر ده: {:,} — الرسائل: {:,}".format(
        users, month, msgs)


def files_kb(u, runner, uid):
    rows = []
    for i, f in enumerate(u.get("files", [])):
        state = "شغال" if runner.is_running(uid, f["name"]) else "متوقف"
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


async def ensure_files(bot, uid, u):
    """Re-download any files missing from local disk (after a restart)."""
    d = user_dir(uid)
    for meta in u.get("files", []):
        path = os.path.join(d, meta["name"])
        if not os.path.exists(path):
            try:
                await download_file(bot, uid, meta["file_id"], meta["name"])
            except Exception as e:
                print("[files] restore failed %s/%s: %r" % (uid, meta["name"], e), flush=True)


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
        return "Pro مواقع (باقي %d يوم)" % days
    return "مجاني (موقع واحد)"


def fmt_plan(db, u):
    if db.pro_active(u):
        days = max(0, int((u["pro_until"] - time.time()) / 86400))
        return "Pro %s (باقي %d يوم)" % (config.LANG_LABEL.get(u.get("pro_lang"), ""), days)
    return "الخطة المجانية"
