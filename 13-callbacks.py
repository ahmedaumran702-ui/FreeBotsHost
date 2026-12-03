import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import config
import util
from handlers_owner import panel_kb

DAYS = [(30, "شهر"), (90, "3 شهور"), (365, "سنة"), (3650, "مدى الحياة")]


def _db(ctx):
    return ctx.bot_data["db"]


async def _grant(bot, db, uid, lang, days):
    u = db.user(uid)
    if not u:
        return False
    u["plan"] = "pro"
    u["pro_lang"] = lang
    u["pro_until"] = int(time.time()) + days * 86400
    u["pro_req"] = None
    db.mark()
    label = dict(DAYS).get(days, "%d يوم" % days)
    try:
        await bot.send_message(
            uid, "🎉 مبروك! اتفعّل اشتراكك Pro %s لمدة %s.\nدلوقتي تقدر ترفع ملفات غير محدودة "
            "وحجم حتى 20 ميجا 🚀" % (config.LANG_LABEL.get(lang, lang), label))
    except Exception:
        pass
    return True


def _dur_kb(prefix, uid, lang):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(lbl, callback_data="%s:%d:%s:%d" % (prefix, uid, lang, d))]
        for d, lbl in DAYS])


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db = _db(ctx)
    runner = ctx.bot_data["runner"]
    q = update.callback_query
    uid = q.from_user.id
    data = q.data or ""
    await q.answer()
    u = db.user(uid)

    if data == "sub:check":
        missing = await util.missing_channels(ctx.bot, db, uid)
        if missing:
            await q.message.reply_text("لسه مش مشترك في الكل 👇", reply_markup=util.join_kb(missing))
        else:
            w = db.state["settings"]["welcome"].format(name=q.from_user.first_name or "", id=uid)
            await q.message.reply_text("✅ تمام!", reply_markup=util.main_menu(db.is_admin(uid)))
            await q.message.reply_text(w)
        return

    # --- user file buttons ---
    if data.startswith("f:") and u:
        act, _, idx = data[2:].partition(":")
        if act == "no":
            return
        try:
            meta = u["files"][int(idx)]
        except (ValueError, IndexError):
            return
        if act == "main":
            u["main"] = meta["name"]
            db.mark()
            if runner.is_running(uid):
                await runner.stop(uid)
                path = os.path.join(util.user_dir(uid), meta["name"])
                await runner.start(uid, path, meta["lang"], meta["name"])
            await q.message.reply_text("📌 الملف الرئيسي بقى: %s" % meta["name"])
        elif act == "del":
            if u.get("main") == meta["name"]:
                await runner.stop(uid)
                u["main"] = None
                u["running"] = False
            u["files"].pop(int(idx))
            db.mark()
            try:
                os.remove(os.path.join(util.user_dir(uid), meta["name"]))
            except OSError:
                pass
            await q.message.reply_text("🗑 اتمسح: %s" % meta["name"])
        return

    # --- pro request from user ---
    if data.startswith("pro:req:") and u:
        lang = data.split(":")[-1]
        if db.pro_active(u) and u.get("pro_lang") == lang:
            await q.message.reply_text("اشتراكك Pro %s شغال أصلاً ✅" % config.LANG_LABEL.get(lang, ""))
            return
        if u.get("pro_req"):
            await q.message.reply_text("طلبك قيد المراجعة بالفعل ⏳")
            return
        u["pro_req"] = lang
        db.mark()
        owner = db.state.get("owner")
        if owner:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ موافقة", callback_data="own:ok:%d:%s" % (uid, lang)),
                InlineKeyboardButton("❌ رفض", callback_data="own:no:%d" % uid)]])
            try:
                await ctx.bot.send_message(
                    owner, "⭐ طلب اشتراك Pro %s\n👤 %s\n📛 @%s\n🆔 <code>%d</code>"
                    % (config.LANG_LABEL.get(lang, lang), u["name"],
                       u.get("username") or "—", uid),
                    parse_mode="HTML", reply_markup=kb)
            except Exception:
                pass
        await q.message.reply_text("✅ طلبك اتبعت لصاحب البوت. هيوصلك الرد هنا.")
        return

    # --- owner: pro request decisions ---
    if data.startswith("own:"):
        if not db.is_owner(uid):
            await q.message.reply_text("🚫 للمالك بس.")
            return
        parts = data.split(":")
        act = parts[1]
        if act == "ok":
            t_uid, lang = int(parts[2]), parts[3]
            await q.message.reply_text("اختار مدة الاشتراك:",
                                       reply_markup=_dur_kb("own:dur", t_uid, lang))
        elif act == "no":
            t_uid = int(parts[2])
            tu = db.user(t_uid)
            if tu:
                tu["pro_req"] = None
                db.mark()
                try:
                    await ctx.bot.send_message(t_uid, "❌ للأسف طلب اشتراكك Pro اترفض.")
                except Exception:
                    pass
            await q.message.reply_text("اترفض ✔️")
        elif act == "dur":
            t_uid, lang, days = int(parts[2]), parts[3], int(parts[4])
            if await _grant(ctx.bot, db, t_uid, lang, days):
                await q.message.reply_text("✅ اتفعّل Pro لـ %d" % t_uid)
        elif act == "bc:send":
            text = ctx.user_data.pop("bc_text", None)
            if not text:
                await q.message.reply_text("مفيش رسالة محفوظة.")
                return
            ok = fail = 0
            for k in list(db.state["users"].keys()):
                try:
                    await ctx.bot.send_message(int(k), "📢 %s" % text)
                    ok += 1
                except Exception:
                    fail += 1
                import asyncio
                await asyncio.sleep(0.06)
            await q.message.reply_text("📢 اتبعتت لـ %d ✅ (فشل %d)" % (ok, fail))
        elif act == "bc:cancel":
            ctx.user_data.pop("bc_text", None)
            await q.message.reply_text("اتلغت 👍")
        return


async def on_callback_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """u:* and o:* — control-card and panel callbacks."""
    db = _db(ctx)
    runner = ctx.bot_data["runner"]
    q = update.callback_query
    uid = q.from_user.id
    data = q.data or ""
    await q.answer()
    if not db.is_admin(uid):
        await q.message.reply_text("🚫 لوحة التحكم للمالك والمشرفين بس.")
        return
    parts = data.split(":")
    act = parts[1]

    if data.startswith("u:"):
        t_uid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        tu = db.user(t_uid)
        if act in ("pro", "prolang", "produr", "revoke", "block", "unblock", "files", "card"):
            if act == "pro":
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("🐍 بايثون", callback_data="u:prolang:%d:python" % t_uid),
                    InlineKeyboardButton("🐘 PHP", callback_data="u:prolang:%d:php" % t_uid)]])
                await q.message.reply_text("Pro لأنهي لغة؟", reply_markup=kb)
            elif act == "prolang":
                await q.message.reply_text("المدة؟",
                                           reply_markup=_dur_kb("u:produr", t_uid, parts[3]))
            elif act == "produr":
                if await _grant(ctx.bot, db, t_uid, parts[3], int(parts[4])):
                    await q.message.reply_text("✅ اتفعّل.")
            elif act == "revoke" and tu:
                tu["plan"], tu["pro_until"], tu["pro_lang"] = "free", 0, None
                db.mark()
                await q.message.reply_text("✅ Pro اتلغى لـ %d" % t_uid)
            elif act in ("block", "unblock") and tu:
                tu["blocked"] = (act == "block")
                if tu["blocked"]:
                    await runner.stop(t_uid)
                    tu["running"] = False
                db.mark()
                await q.message.reply_text("✅ %s %s" % (tu["name"],
                                           "اتحظر 🚫" if tu["blocked"] else "اتفك حظره"))
            elif act == "files" and tu:
                files = "\n".join("• %s (%s%s)" % (f["name"], f["lang"],
                                  " ⭐رئيسي" if tu.get("main") == f["name"] else "")
                                  for f in tu.get("files", [])) or "مفيش ملفات"
                await q.message.reply_text(
                    "📁 ملفات %s:\n%s\n▶️ شغال: %s"
                    % (tu["name"], files, "نعم" if runner.is_running(t_uid) else "لا"))
            elif act == "card" and tu:
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("⭐ Pro", callback_data="u:pro:%d" % t_uid),
                    InlineKeyboardButton("🚫 حظر/فك", callback_data="u:%s:%d" % (
                        "unblock" if tu.get("blocked") else "block", t_uid)),
                    InlineKeyboardButton("📁", callback_data="u:files:%d" % t_uid)],
                    [InlineKeyboardButton("❌ إلغاء Pro", callback_data="u:revoke:%d" % t_uid)]])
                await q.message.reply_text(
                    "👤 %s\n📛 @%s\n🆔 <code>%d</code>\n⭐ %s\n📁 %d ملف | 👥 %d دعوة"
                    % (tu["name"], tu.get("username") or "—", t_uid,
                       util.fmt_plan(db, tu), len(tu.get("files", [])), tu.get("refs", 0)),
                    parse_mode="HTML", reply_markup=kb)
        return

    # --- o:* panel ops ---
    s = db.state["settings"]
    owner_only = {"ch", "chadd", "chdel", "rename", "welcome", "gift", "gift:tog",
                  "gift:type", "admins", "adm:add", "adm:del", "notify", "maint"}
    if act in owner_only and not db.is_owner(uid):
        await q.message.reply_text("🚫 دي للمالك بس.")
        return

    if act == "stats":
        users = db.state["users"]
        today = int(time.time()) - 86400
        new_today = sum(1 for x in users.values() if x.get("joined", 0) > today)
        files = sum(len(x.get("files", [])) for x in users.values())
        pro = sum(1 for x in users.values() if db.pro_active(x))
        refs = sum(x.get("refs", 0) for x in users.values())
        await q.message.reply_text(
            "📊 الإحصائيات:\n👥 المستخدمون: %d (+%d النهاردة)\n⭐ Pro: %d\n"
            "▶️ بوتات شغالة دلوقتي: %d\n📁 إجمالي الملفات: %d\n🔗 دعوات: %d"
            % (len(users), new_today, pro, runner.running_count(), files, refs))
    elif act == "users":
        rows = []
        recent = sorted(users.items(), key=lambda kv: kv[1].get("joined", 0), reverse=True)[:15]
        for k, x in recent:
            rows.append([InlineKeyboardButton(
                "%s %s (@%s)" % ("⭐" if db.pro_active(x) else "👤", x["name"][:20],
                                 x.get("username") or "—"),
                callback_data="u:card:%s" % k)])
        await q.message.reply_text("👥 آخر المستخدمين:",
                                   reply_markup=InlineKeyboardMarkup(rows) if rows else None)
    elif act == "bc":
        ctx.user_data["await"] = "broadcast"
        await q.message.reply_text("📢 ابعت الرسالة اللي عايز توصل لكل المستخدمين:")
    elif act == "prouser":
        ctx.user_data["await"] = "pro_user"
        await q.message.reply_text("⭐ ابعت يوزر الشخص (بالـ @) أو رقمه (ID) عشان تفعّل له Pro:")
    elif act == "ch":
        rows = [[InlineKeyboardButton("🗑 %s" % c, callback_data="o:chdel:%d" % i)]
                for i, c in enumerate(s["forced_channels"])]
        rows.append([InlineKeyboardButton("➕ إضافة قناة", callback_data="o:chadd")])
        await q.message.reply_text("📢 القنوات الإجبارية (%d):" % len(s["forced_channels"]),
                                   reply_markup=InlineKeyboardMarkup(rows))
    elif act == "chadd":
        ctx.user_data["await"] = "add_channel"
        await q.message.reply_text("ابعت يوزر القناة (مثال @mychannel):")
    elif act == "chdel":
        try:
            s["forced_channels"].pop(int(parts[2]))
            db.mark()
        except (ValueError, IndexError):
            pass
        await q.message.reply_text("🗑 اتشالت.")
    elif act == "rename":
        ctx.user_data["await"] = "rename"
        await q.message.reply_text("✏️ ابعت الاسم الجديد للبوت:")
    elif act == "welcome":
        ctx.user_data["await"] = "welcome"
        await q.message.reply_text(
            "💬 رسالة الترحيب الحالية:\n%s\n\nابعت الجديدة ({name} = الاسم، {id} = الرقم):"
            % s["welcome"])
    elif data == "o:gift":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎁 الهدية: %s" % ("✅" if s["gift_enabled"] else "❌"),
                                  callback_data="o:gift:tog"),
             InlineKeyboardButton("النوع: %s" % ("أماكن ملفات" if s["gift_type"] == "slots"
                                                 else "ساعات Pro"),
                                  callback_data="o:gift:type")],
            [InlineKeyboardButton("القيمة: %s" % s["gift_amount"], callback_data="o:gift:amt")]])
        await q.message.reply_text("🎁 إعدادات الهدية اليومية:", reply_markup=kb)
    elif data.startswith("o:gift:"):
        sub = parts[2]
        if sub == "tog":
            s["gift_enabled"] = not s["gift_enabled"]
        elif sub == "type":
            s["gift_type"] = "pro_hours" if s["gift_type"] == "slots" else "slots"
        elif sub == "amt":
            ctx.user_data["await"] = "gift_amount"
            await q.message.reply_text("ابعت القيمة (رقم):")
            return
        db.mark()
        await q.message.reply_text("✅ اتحدّثت.")
    elif act == "admins":
        rows = []
        for a in db.state["admins"]:
            au = db.user(a)
            rows.append([InlineKeyboardButton("🗑 %s" % (au["name"] if au else a),
                                              callback_data="o:adm:del:%d" % a)])
        rows.append([InlineKeyboardButton("➕ إضافة مشرف", callback_data="o:adm:add")])
        await q.message.reply_text("👮 المشرفون (%d):" % len(db.state["admins"]),
                                   reply_markup=InlineKeyboardMarkup(rows))
    elif act == "adm":
        if parts[2] == "add":
            ctx.user_data["await"] = "add_admin"
            await q.message.reply_text("ابعت يوزر المشرف الجديد (بالـ @) أو رقمه:")
        elif parts[2] == "del":
            try:
                db.state["admins"].remove(int(parts[3]))
                db.mark()
            except (ValueError, IndexError):
                pass
            await q.message.reply_text("🗑 اتشال من المشرفين.")
    elif act == "notify":
        s["join_notify"] = not s["join_notify"]
        db.mark()
        await q.message.reply_text("🔔 إشعارات الانضمام: %s"
                                   % ("شغالة ✅" if s["join_notify"] else "متوقفة ❌"))
    elif act == "maint":
        s["maintenance"] = not s["maintenance"]
        db.mark()
        await q.message.reply_text("🛠 وضع الصيانة: %s"
                                   % ("شغال (المستخدمين مش هيقدروا يرفعوا)" if s["maintenance"]
                                      else "متوقف"))
