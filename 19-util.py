import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

import config

BTN_UPLOAD = "📤 رفع ملف"
BTN_FILES = "📁 ملفاتي"
BTN_RUN = "▶️ تشغيل"
BTN_STOP = "⏹ إيقاف"
BTN_RESTART = "🔄 إعادة تشغيل"
BTN_LOGS = "📜 السجلات"
BTN_PRO = "⭐ اشتراك Pro"
BTN_GIFT = "🎁 الهدية اليومية"
BTN_INVITE = "🔗 رابط الدعوة"
BTN_ACCOUNT = "ℹ️ حسابي"
BTN_PANEL = "🛠 لوحة التحكم"

MENU_BTNS = [BTN_UPLOAD, BTN_FILES, BTN_RUN, BTN_STOP, BTN_RESTART, BTN_LOGS,
             BTN_PRO, BTN_GIFT, BTN_INVITE, BTN_ACCOUNT]


def main_menu(admin=False, has_files=True):
    rows = [
        [BTN_UPLOAD, BTN_FILES],
    ]
    if has_files:
        rows.append([BTN_RUN, BTN_STOP, BTN_RESTART])
        rows.append([BTN_LOGS, BTN_ACCOUNT])
    else:
        rows.append([BTN_ACCOUNT])
    rows.append([BTN_PRO, BTN_GIFT, BTN_INVITE])
    if admin:
        rows.append([BTN_PANEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def user_dir(uid):
    d = os.path.join(config.USERS_DIR, str(uid))
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


async def download_file(bot, uid, file_id, fname):
    d = user_dir(uid)
    path = os.path.join(d, fname)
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
    for ch in db.state["settings"].get("forced_channels", []):
        try:
            m = await bot.get_chat_member(ch, uid)
            if m.status in ("left", "kicked"):
                missing.append(ch)
        except Exception:
            pass
    return missing


def join_kb(channels):
    rows = []
    for ch in channels:
        uname = ch.lstrip("@")
        rows.append([InlineKeyboardButton("📢 اشترك في %s" % ch, url="https://t.me/%s" % uname)])
    rows.append([InlineKeyboardButton("✅ اشتركت، تأكد", callback_data="sub:check")])
    return InlineKeyboardMarkup(rows)


def fmt_plan(db, u):
    if db.pro_active(u):
        days = max(0, int((u["pro_until"] - time.time()) / 86400))
        return "Pro %s (باقي %d يوم)" % (config.LANG_LABEL.get(u.get("pro_lang"), ""), days)
    return "مجانية"
