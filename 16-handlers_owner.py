import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import config
import util
from db import INVITE_REWARD


def _db(ctx):
    return ctx.bot_data["db"]


async def ban_and_report(bot, db, runner, uid, u, path, fname, reason, ban=True):
    """Hostile upload: never store it, ban the account, send the file to the owner."""
    print("[scan] %s uid=%s file=%s reason=%s"
          % ("banned" if ban else "rejected", uid, fname, reason), flush=True)
    if ban:
        u["blocked"] = True
        for m in u.get("files", []):
            m["running"] = False
        db.mark()
    try:
        if runner is not None:
            await runner.stop_all(uid)
    except Exception as e:
        print("[scan] stop_all failed: %r" % e, flush=True)
    # always the owner's own chat with the bot (the backup chat), never anyone else
    owner = config.BACKUP_CHAT_ID or db.state.get("owner")
    if not owner:
        print("[scan] no owner to report to", flush=True)
        return
    uname = (u.get("username") or "").strip()
    user_line = ("@" + uname) if uname else "مفيش"
    head = ("تم حظر مستخدم: ملف فيه كود خطير.\n" if ban else
            "ملف مرفوض (من غير حظر): فيه استدعاء خطير.\n")
    tail = ("الملف مرفق للمراجعة، والحساب اتوقف وكل بوتاته اتقفلت."
            if ban else "الملف مرفق للمراجعة، والحساب شغال عادي.")
    caption = (head +
               "الاسم: %s\nاليوزر: %s\nالرقم: %s\n"
               "الملف: %s\nالسبب: %s\n\n" % (
                   u.get("name") or "بدون اسم", user_line, uid,
                   fname or "ملف", reason) + tail)
    try:
        with open(path, "rb") as fh:
            await bot.send_document(owner, fh, filename=(fname or "upload.bin")[:64],
                                    caption=caption[:1000])
        return
    except Exception as e:
        print("[scan] attach failed: %r" % e, flush=True)
    try:
        await bot.send_message(owner, caption + "\n(تعذر إرفاق الملف)")
    except Exception as e:
        print("[scan] report failed: %r" % e, flush=True)


async def new_user_card(bot, db, uid, u, ref_by=None):
    owner = db.state.get("owner")
    if not owner:
        print("[owner] notify skipped: no owner set", flush=True)
        return
    ref_txt = ""
    if ref_by and db.user(ref_by):
        r = db.user(ref_by)
        ref_txt = "\nجه عن طريق: %s" % (r.get("username") or ref_by)
    uname = (u.get("username") or "").strip()
    user_line = ("@" + uname) if uname else "مفيش"
    total = len(db.state.get("users", {}))
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("فعّل Pro", callback_data="u:pro:%d" % uid),
        InlineKeyboardButton("حظر", callback_data="u:block:%d" % uid)],
        [InlineKeyboardButton("ملفاته", callback_data="u:files:%d" % uid)]])
    import html as _html
    try:
        await bot.send_message(
            owner,
            "مستخدم جديد!\nالاسم: %s\nاليوزر: %s\nالرقم: <code>%d</code>\n"
            "عدد المستخدمين دلوقتي: <b>%d</b>%s"
            % (_html.escape(str(u.get("name") or "بدون اسم"), quote=False),
               _html.escape(user_line, quote=False),
               uid, total, ref_txt),
            parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        print("[owner] notify failed: %r" % e, flush=True)


async def referral_reward(bot, db, ref_by):
    ru = db.user(ref_by)
    if not ru:
        return
    ru["points"] = ru.get("points", 0) + INVITE_REWARD
    db.mark()
    try:
        await bot.send_message(ref_by, "حد دخل برابط الدعوة بتاعك! اتضافت %d نقطة. "
                                       "رصيدك دلوقتي: %d"
                               % (INVITE_REWARD, ru["points"]))
    except Exception:
        pass


def panel_kb(db):
    s = db.state["settings"]
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("إحصائيات", callback_data="o:stats"),
         InlineKeyboardButton("المستخدمون", callback_data="o:users")],
        [InlineKeyboardButton("رسالة جماعية", callback_data="o:bc"),
         InlineKeyboardButton("فعّل Pro باليوزر", callback_data="o:prouser")],
        [InlineKeyboardButton("فعّل اشتراك مواقع باليوزر",
                              callback_data="o:prousersite")],
        [InlineKeyboardButton("القنوات الإجبارية", callback_data="o:ch"),
         InlineKeyboardButton("اسم البوت", callback_data="o:rename")],
        [InlineKeyboardButton("رسالة الترحيب", callback_data="o:welcome"),
         InlineKeyboardButton("الهدية اليومية", callback_data="o:gift")],
        [InlineKeyboardButton("المشرفون", callback_data="o:admins"),
         InlineKeyboardButton("المحظورون", callback_data="o:blocked")],
        [InlineKeyboardButton("بحث عن مستخدم", callback_data="o:search"),
         InlineKeyboardButton("إعادة تشغيل تلقائي: %s" % ("شغالة" if s.get("auto_restart", True) else "متوقفة"),
                              callback_data="o:autorestart")],
        [InlineKeyboardButton("إشعارات الانضمام: %s" % ("شغالة" if s["join_notify"] else "متوقفة"),
                              callback_data="o:notify"),
         InlineKeyboardButton("صيانة: %s" % ("شغالة" if s["maintenance"] else "متوقفة"),
                              callback_data="o:maint")],
        [InlineKeyboardButton("تعديل نص الصيانة", callback_data="o:mainttext")],
    ])


async def show_panel(target_message, db):
    users = db.state["users"]
    pro = sum(1 for u in users.values() if db.pro_active(u))
    await target_message.reply_text(
        "لوحة التحكم\n%d مستخدم | %d Pro" % (len(users), pro),
        reply_markup=panel_kb(db))


def _channel_from_link(text):
    """Extract a public @username from a channel/group link or handle."""
    t = text.strip()
    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,})", t)
    if m:
        return "@" + m.group(1)
    if t.startswith("@"):
        return t
    if re.match(r"^[A-Za-z0-9_]{4,}$", t):
        return "@" + t
    return None


async def owner_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Group 0: panel button + awaiting-input flows. Falls through silently otherwise."""
    db = _db(ctx)
    if update.effective_user is None:
        return
    uid = update.effective_user.id
    if not db.is_admin(uid):
        return
    text = (update.message.text or "").strip()
    word = util.norm(text)
    awaiting = ctx.user_data.pop("await", None)

    if word == util.BTN_BACK:
        await update.message.reply_text(
            util.menu_hint(db.is_admin(uid)),
            reply_markup=util.main_menu(db.is_admin(uid)))
        return
    if word == util.BTN_PANEL:
        await update.message.reply_text("لوحة التحكم",
                                        reply_markup=util.section_kb())
        await show_panel(update.message, db)
        return
    if not awaiting:
        return
    is_owner = db.is_owner(uid)

    if awaiting == "broadcast":
        ctx.user_data["bc_text"] = text
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("ابعت", callback_data="own:bc:send")],
            [InlineKeyboardButton("ابعت وثبّت في كل شات",
                                  callback_data="own:bc:sendpin")],
            [InlineKeyboardButton("إلغاء", callback_data="own:bc:cancel")]])
        await update.message.reply_text(
            "الرسالة:\n%s\n\nهتتبعت لـ %d مستخدم. تحب تبعت بس ولا تبعت وتثبّتها "
            "في شات كل واحد؟" % (text, len(db.state["users"])), reply_markup=kb)
    elif awaiting == "welcome" and is_owner:
        db.state["settings"]["welcome"] = text
        db.mark()
        await update.message.reply_text("رسالة الترحيب اتحدّثت.")
    elif awaiting == "maint_text" and is_owner:
        db.state["settings"]["maintenance_text"] = text
        db.mark()
        await update.message.reply_text("نص رسالة الصيانة اتحدّث.")
    elif awaiting == "user_search":
        q = text.lstrip("@").lower()
        rows = []
        for k, x in db.state["users"].items():
            if (q in k or q in (x.get("username") or "").lower()
                    or q in (x.get("name") or "").lower()):
                rows.append([InlineKeyboardButton(
                    "%s (@%s) - %s" % (x["name"][:20], x.get("username") or "—", k),
                    callback_data="u:card:%s" % k)])
            if len(rows) >= 10:
                break
        if rows:
            await update.message.reply_text("نتائج البحث:",
                                            reply_markup=InlineKeyboardMarkup(rows))
        else:
            await update.message.reply_text("مفيش مستخدم مطابق لـ: %s" % text)
    elif awaiting == "rename" and is_owner:
        try:
            await ctx.bot.set_my_name(text)
            await update.message.reply_text("اسم البوت بقى: %s" % text)
        except Exception as e:
            await update.message.reply_text("تليجرام رفض الاسم: %s" % e)
    elif awaiting == "add_channel" and is_owner:
        if "t.me/+" in text or "joinchat" in text:
            await update.message.reply_text(
                "لينكات الدعوة الخاصة مش بتنفع. ابعت اللينك العام بتاع القناة"
                "(https://t.me/username) أو يوزرها.")
            return
        uname = _channel_from_link(text)
        if not uname:
            await update.message.reply_text(
                "مش فاهم اللينك ده. ابعت لينك القناة زي https://t.me/mychannel")
            return
        try:
            chat = await ctx.bot.get_chat(uname)
        except Exception:
            await update.message.reply_text(
                "مش قادر أوصل للقناة دي. اتأكد إن اللينك صح والقناة عامة.")
            return
        try:
            me = await ctx.bot.get_me()
            member = await ctx.bot.get_chat_member(chat.id, me.id)
            ok_admin = member.status in ("administrator", "creator")
        except Exception:
            ok_admin = False
        if not ok_admin:
            await update.message.reply_text(
                "البوت لازم يكون أدمن في «%s» الأول. ضيفه أدمن وبعدين ابعت اللينك تاني."
                % (chat.title or uname))
            return
        entry = {"id": chat.id, "title": chat.title or uname,
                 "url": "https://t.me/%s" % uname.lstrip("@")}
        s = db.state["settings"]
        if any((e.get("id") if isinstance(e, dict) else e) == entry["id"]
               for e in s["forced_channels"]):
            await update.message.reply_text("القناة دي متسجلة أصلاً: %s" % entry["title"])
            return
        s["forced_channels"].append(entry)
        db.mark()
        await update.message.reply_text("اتسجلت قناة الاشتراك الإجباري: %s" % entry["title"])
    elif awaiting == "gift_amount" and is_owner:
        try:
            db.state["settings"]["gift_amount"] = max(1, int(text))
            db.mark()
            await update.message.reply_text("قيمة الهدية: %s" % text)
        except ValueError:
            await update.message.reply_text("ابعت رقم.")
    elif awaiting == "add_admin" and is_owner:
        t_uid, t_u = (int(text), db.user(int(text))) if text.isdigit() \
            else db.find_by_username(text)
        if t_uid:
            if t_uid not in db.state["admins"]:
                db.state["admins"].append(t_uid)
                db.mark()
            await update.message.reply_text("%s بقى مشرف." % (t_u["name"] if t_u else t_uid))
        else:
            await update.message.reply_text("مش لاقي اليوزر ده. لازم يكون فتح البوت الأول.")
    elif awaiting == "pro_user_site" and is_owner:
        t_uid, t_u = (int(text), db.user(int(text))) if text.isdigit() \
            else db.find_by_username(text)
        if not t_uid:
            await update.message.reply_text("مش لاقي اليوزر ده. لازم يكون فتح البوت الأول.")
            return
        from callbacks import DAYS as _DAYS
        btns = [InlineKeyboardButton(lbl, callback_data="u:sprodur:%d:%d" % (t_uid, d))
                for d, lbl in _DAYS]
        await update.message.reply_text(
            "مدة اشتراك استضافة المواقع لـ %s (@%s)؟"
            % (t_u["name"], t_u.get("username") or "—"),
            reply_markup=InlineKeyboardMarkup([btns[:4], btns[4:]]))
    elif awaiting == "pro_user":
        t_uid, t_u = (int(text), db.user(int(text))) if text.isdigit() \
            else db.find_by_username(text)
        if not t_uid:
            await update.message.reply_text("مش لاقي اليوزر ده. لازم يكون فتح البوت الأول.")
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("بايثون", callback_data="u:prolang:%d:python" % t_uid),
            InlineKeyboardButton("PHP", callback_data="u:prolang:%d:php" % t_uid)]])
        await update.message.reply_text("فعّل Pro لـ %s (@%s) في أنهي لغة؟"
                                        % (t_u["name"], t_u.get("username") or "—"),
                                        reply_markup=kb)
