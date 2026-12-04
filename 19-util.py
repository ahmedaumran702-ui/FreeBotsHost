import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

import config

BTN_UPLOAD = "رفع ملف"
BTN_FILES = "ملفاتي"
BTN_PRO = "اشتراك Pro"
BTN_GIFT = "الهدية اليومية"
BTN_INVITE = "رابط الدعوة"
BTN_ACCOUNT = "حسابي"
BTN_PANEL = "لوحة التحكم"
BTN_TIPS = "نصائح"
BTN_SITES = "مواقعي"
BTN_BACK = "رجوع"


def section_kb():
    """Minimal keyboard while inside a section: only a back button."""
    return ReplyKeyboardMarkup([[BTN_BACK]], resize_keyboard=True)


def main_menu(admin=False):
    rows = [
        [BTN_UPLOAD, BTN_FILES],
        [BTN_ACCOUNT, BTN_INVITE],
        [BTN_SITES, BTN_PRO],
        [BTN_GIFT, BTN_TIPS],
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


def files_kb(u, runner, uid):
    rows = []
    for i, f in enumerate(u.get("files", [])):
        state = "شغال" if runner.is_running(uid, f["name"]) else "متوقف"
        rows.append([InlineKeyboardButton("%s [%s]" % (f["name"], state),
                                          callback_data="f:open:%d" % i)])
    return InlineKeyboardMarkup(rows) if rows else None


def file_kb(idx, running):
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
