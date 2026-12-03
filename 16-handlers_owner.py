import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import config
import util


def _db(ctx):
    return ctx.bot_data["db"]


async def new_user_card(bot, db, uid, u, ref_by=None):
    owner = db.state.get("owner")
    if not owner:
        return
    ref_txt = ""
    if ref_by and db.user(ref_by):
        r = db.user(ref_by)
        ref_txt = "\n🔗 جه عن طريق: %s" % (r.get("username") or ref_by)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("⭐ فعّل Pro", callback_data="u:pro:%d" % uid),
        InlineKeyboardButton("🚫 حظر", callback_data="u:block:%d" % uid)],
        [InlineKeyboardButton("📁 ملفاته", callback_data="u:files:%d" % uid)]])
    try:
        await bot.send_message(
            owner,
            "🆕 مستخدم جديد!\n👤 %s\n📛 @%s\n🆔 <code>%d</code>%s"
            % (u["name"], u.get("username") or "—", uid, ref_txt),
            parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        print("[owner] notify failed: %r" % e, flush=True)


async def referral_reward(bot, db, ref_by):
    ru = db.user(ref_by)
    if not ru:
        return
    n = db.state["settings"].get("invites_reward", 5)
    if ru.get("refs", 0) > 0 and ru["refs"] % n == 0:
        ru["extra_slots"] = ru.get("extra_slots", 0) + 2
        ru["extra_slots_until"] = max(time.time(), ru.get("extra_slots_until", 0)) + 7 * 86400
        db.mark()
        try:
            await bot.send_message(ref_by, "🎉 وصلت %d دعوة! خدت +2 مكان ملفات لمدة أسبوع."
                                   % ru["refs"])
        except Exception:
            pass


def panel_kb(db):
    s = db.state["settings"]
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 إحصائيات", callback_data="o:stats"),
         InlineKeyboardButton("👥 المستخدمون", callback_data="o:users")],
        [InlineKeyboardButton("📢 رسالة جماعية", callback_data="o:bc"),
         InlineKeyboardButton("⭐ فعّل Pro باليوزر", callback_data="o:prouser")],
        [InlineKeyboardButton("📢 القنوات الإجبارية", callback_data="o:ch"),
         InlineKeyboardButton("✏️ اسم البوت", callback_data="o:rename")],
        [InlineKeyboardButton("💬 رسالة الترحيب", callback_data="o:welcome"),
         InlineKeyboardButton("🎁 الهدية اليومية", callback_data="o:gift")],
        [InlineKeyboardButton("👮 المشرفون", callback_data="o:admins")],
        [InlineKeyboardButton("🔔 إشعارات الانضمام: %s" % ("✅" if s["join_notify"] else "❌"),
                              callback_data="o:notify"),
         InlineKeyboardButton("🛠 صيانة: %s" % ("✅" if s["maintenance"] else "❌"),
                              callback_data="o:maint")],
    ])


async def show_panel(target_message, db):
    users = db.state["users"]
    pro = sum(1 for u in users.values() if db.pro_active(u))
    await target_message.reply_text(
        "🛠 لوحة التحكم\n👥 %d مستخدم | ⭐ %d Pro" % (len(users), pro),
        reply_markup=panel_kb(db))


async def owner_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Group 0: panel button + awaiting-input flows. Falls through silently otherwise."""
    db = _db(ctx)
    uid = update.effective_user.id
    if not db.is_admin(uid):
        return
    text = (update.message.text or "").strip().replace("\ufe0f", "")
    awaiting = ctx.user_data.pop("await", None)

    if text == util.BTN_PANEL:
        await show_panel(update.message, db)
        return
    if not awaiting:
        return
    is_owner = db.is_owner(uid)

    if awaiting == "broadcast":
        ctx.user_data["bc_text"] = text
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ ابعت", callback_data="own:bc:send"),
            InlineKeyboardButton("❌ إلغاء", callback_data="own:bc:cancel")]])
        await update.message.reply_text("📢 الرسالة:\n%s\n\nتتبعت لـ %d مستخدم. متأكد؟"
                                        % (text, len(db.state["users"])), reply_markup=kb)
    elif awaiting == "welcome" and is_owner:
        db.state["settings"]["welcome"] = text
        db.mark()
        await update.message.reply_text("✅ رسالة الترحيب اتحدّثت.")
    elif awaiting == "rename" and is_owner:
        try:
            await ctx.bot.set_my_name(text)
            await update.message.reply_text("✅ اسم البوت بقى: %s" % text)
        except Exception as e:
            await update.message.reply_text("❌ تليجرام رفض الاسم: %s" % e)
    elif awaiting == "add_channel" and is_owner:
        ch = text if text.startswith("@") else "@" + text.lstrip("@")
        db.state["settings"]["forced_channels"].append(ch)
        db.mark()
        await update.message.reply_text(
            "✅ اضافيت %s. مهم: ضيف البوت أدمن في القناة عشان يقدر يتأكد من الاشتراك." % ch)
    elif awaiting == "gift_amount" and is_owner:
        try:
            db.state["settings"]["gift_amount"] = max(1, int(text))
            db.mark()
            await update.message.reply_text("✅ قيمة الهدية: %s" % text)
        except ValueError:
            await update.message.reply_text("❌ ابعت رقم.")
    elif awaiting == "add_admin" and is_owner:
        t_uid, t_u = (int(text), db.user(int(text))) if text.isdigit() \
            else db.find_by_username(text)
        if t_uid:
            if t_uid not in db.state["admins"]:
                db.state["admins"].append(t_uid)
                db.mark()
            await update.message.reply_text("✅ %s بقى مشرف." % (t_u["name"] if t_u else t_uid))
        else:
            await update.message.reply_text("❌ مش لاقي اليوزر ده. لازم يكون فتح البوت الأول.")
    elif awaiting == "pro_user":
        t_uid, t_u = (int(text), db.user(int(text))) if text.isdigit() \
            else db.find_by_username(text)
        if not t_uid:
            await update.message.reply_text("❌ مش لاقي اليوزر ده. لازم يكون فتح البوت الأول.")
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🐍 بايثون", callback_data="u:prolang:%d:python" % t_uid),
            InlineKeyboardButton("🐘 PHP", callback_data="u:prolang:%d:php" % t_uid)]])
        await update.message.reply_text("فعّل Pro لـ %s (@%s) في أنهي لغة؟"
                                        % (t_u["name"], t_u.get("username") or "—"),
                                        reply_markup=kb)
