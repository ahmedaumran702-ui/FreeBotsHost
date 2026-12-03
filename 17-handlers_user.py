import asyncio
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import config
import util
from handlers_owner import new_user_card, referral_reward


def _db(ctx):
    return ctx.bot_data["db"]


def _runner(ctx):
    return ctx.bot_data["runner"]


ABOUT_TEXT = ("\U0001f916 \u0628\u0648\u062a \u0627\u0633\u062a\u0636\u0627\u0641\u0629 \u0628\u0648\u062a\u0627\u062a \u0645\u062c\u0627\u0646\u064a.\n"
              "\u0627\u0631\u0641\u0639 \u0645\u0644\u0641\u0627\u062a \u0628\u0627\u064a\u062b\u0648\u0646 \u0623\u0648 PHP \u0648\u0647\u062a\u0634\u062a\u063a\u0644 \u0639\u0644\u0649 \u0637\u0648\u0644.\n"
              "\u0627\u0644\u062e\u0637\u0629 \u0627\u0644\u0645\u062c\u0627\u0646\u064a\u0629: 10 \u0645\u0644\u0641\u0627\u062a\u060c \u0643\u0644 \u0645\u0644\u0641 \u062d\u062a\u0649 1 \u0645\u064a\u062c\u0627.\n"
              "Pro: \u0645\u0644\u0641\u0627\u062a \u0628\u0644\u0627 \u062d\u062f\u0648\u062f.\n"
              "\u0644\u0644\u0645\u0633\u0627\u0639\u062f\u0629 \u0643\u0644\u0645 \u0635\u0627\u062d\u0628 \u0627\u0644\u0628\u0648\u062a.")


async def cmd_about(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(ABOUT_TEXT)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db = _db(ctx)
    uid = update.effective_user.id
    ref_by = None
    if ctx.args and ctx.args[0].startswith("ref_"):
        try:
            ref_by = int(ctx.args[0][4:])
        except ValueError:
            ref_by = None
    u, is_new = db.ensure_user(uid, update.effective_user.full_name,
                               update.effective_user.username, ref_by)
    me = await ctx.bot.get_me()
    db.state["bot_username"] = me.username
    db.mark()
    if u.get("blocked"):
        await update.message.reply_text("🚫 حسابك متوقف. كلم صاحب البوت.")
        return
    missing = await util.missing_channels(ctx.bot, db, uid)
    if missing:
        await update.message.reply_text("لازم تشترك في القنوات دي الأول 👇",
                                        reply_markup=util.join_kb(missing))
        return
    welcome = db.state["settings"]["welcome"].format(
        name=update.effective_user.first_name or "", id=uid)
    plan = "Pro \u2728" if db.pro_active(u) else "\u0645\u062c\u0627\u0646\u064a\u0629"
    await update.message.reply_text(
        welcome + "\n\n\U0001f4cb \u062e\u0637\u062a\u0643 \u0627\u0644\u062d\u0627\u0644\u064a\u0629: " + plan,
        reply_markup=util.main_menu(db.is_admin(uid), bool(u.get("files"))))
    if is_new and db.state["settings"].get("join_notify"):
        await new_user_card(ctx.bot, db, uid, u, ref_by)
    if is_new and ref_by:
        await referral_reward(ctx.bot, db, ref_by)


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db, runner = _db(ctx), _runner(ctx)
    uid = update.effective_user.id
    u = db.user(uid)
    if not u or u.get("blocked"):
        return
    if db.state["settings"].get("maintenance") and not db.is_admin(uid):
        await update.message.reply_text("🛠 البوت في صيانة دلوقتي، جرب بعدين.")
        return
    missing = await util.missing_channels(ctx.bot, db, uid)
    if missing:
        await update.message.reply_text("اشترك في القنوات الأول 👇",
                                        reply_markup=util.join_kb(missing))
        return
    doc = update.message.document
    fname = os.path.basename(doc.file_name or "")
    lang = util.lang_of(fname)
    if not lang:
        await update.message.reply_text("ابعت ملف بايثون (.py) أو PHP (.php) بس.")
        return
    if db.pro_active(u) and u.get("pro_lang") and lang != u["pro_lang"]:
        await update.message.reply_text(
            "اشتراكك Pro للـ %s بس. للغة التانية جدّد أو غيّر اشتراكك من ⭐ اشتراك Pro."
            % config.LANG_LABEL.get(u["pro_lang"], ""))
        return
    max_files, max_size = db.limits(u)
    names = [f["name"] for f in u["files"]]
    if fname not in names and len(u["files"]) >= max_files:
        await update.message.reply_text(
            "وصلت للحد الأقصى (%d ملف). امسح ملف أو اشترك في Pro ⭐" % max_files)
        return
    if doc.file_size and doc.file_size > max_size:
        await update.message.reply_text(
            "الملف أكبر من المسموح (%d ميجا)." % (max_size // 1048576))
        return
    msg = await update.message.reply_text("⏳ بفحص الملف...")
    path = await util.download_file(ctx.bot, uid, doc.file_id, fname)
    ok, out = await _syntax_check(path, lang)
    if not ok:
        try:
            os.remove(path)
        except OSError:
            pass
        await msg.edit_text("❌ في خطأ في الملف:\n<code>%s</code>" % out[-1500:],
                            parse_mode="HTML")
        return
    meta = {"name": fname, "file_id": doc.file_id, "lang": lang,
            "size": doc.file_size or 0}
    if fname in names:
        u["files"][names.index(fname)] = meta
    else:
        u["files"].append(meta)
    if not u.get("main"):
        u["main"] = fname
    db.mark()
    if u["main"] == fname:
        await runner.stop(uid)
        ok2, msg2 = await runner.start(uid, path, lang, fname)
        u["running"] = ok2
        db.mark()
        await msg.edit_text("✅ الملف سليم. %s (الملف الرئيسي: %s)" % (msg2, fname))
        await update.message.reply_text(
            "دلوقتي تقدر تتحكم في التشغيل من القايمة 👇",
            reply_markup=util.main_menu(db.is_admin(uid), True))
    else:
        await msg.edit_text("✅ الملف اترفع. عشان تشغّله خليه الرئيسي من 📁 ملفاتي.")


async def _syntax_check(path, lang):
    if lang == "python":
        cmd = ["python3", "-c",
               "import py_compile,sys;py_compile.compile(sys.argv[1],cfile='/tmp/pc_%d.pyc',doraise=True)" % os.getpid(),
               path]
    else:
        cmd = ["php", "-l", path]
    try:
        p = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=20)
        return p.returncode == 0, out.decode("utf-8", "replace")
    except Exception as e:
        return False, str(e)


async def _need_main(update, u):
    if not u.get("main"):
        await update.message.reply_text("ارفع ملف الأول من 📤 رفع ملف.")
        return False
    return True


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db, runner = _db(ctx), _runner(ctx)
    uid = update.effective_user.id
    u = db.user(uid)
    if not u or u.get("blocked"):
        return
    text = (update.message.text or "").strip().replace("\ufe0f", "")

    if text == util.BTN_UPLOAD:
        await update.message.reply_text(
            "اختار نوع الملف وابعته كـ Document (مش نص):\n🐍 بايثون: ملف .py\n🐘 PHP: ملف .php\n"
            "الملف بيتفحص وبيشتغل على طول لو سليم.")
    elif text == util.BTN_FILES:
        await _files_menu(update, u)
    elif text == util.BTN_RUN:
        if not await _need_main(update, u):
            return
        await util.ensure_files(ctx.bot, uid, u)
        path = os.path.join(util.user_dir(uid), u["main"])
        lang = util.lang_of(u["main"])
        ok, msg = await runner.start(uid, path, lang, u["main"])
        u["running"] = ok
        db.mark()
        await update.message.reply_text(msg + ("\n📄 %s" % u["main"] if ok else ""))
    elif text == util.BTN_STOP:
        ok, msg = await runner.stop(uid)
        u["running"] = False
        db.mark()
        await update.message.reply_text(msg)
    elif text == util.BTN_RESTART:
        if not await _need_main(update, u):
            return
        await util.ensure_files(ctx.bot, uid, u)
        await runner.stop(uid)
        path = os.path.join(util.user_dir(uid), u["main"])
        ok, msg = await runner.start(uid, path, util.lang_of(u["main"]), u["main"])
        u["running"] = ok
        db.mark()
        await update.message.reply_text("🔄 " + msg)
    elif text == util.BTN_LOGS:
        runner.truncate_log(uid)
        await update.message.reply_text("<pre>%s</pre>" % runner.tail_log(uid),
                                        parse_mode="HTML")
    elif text == util.BTN_ACCOUNT:
        max_files, max_size = db.limits(u)
        me = await ctx.bot.get_me()
        await update.message.reply_text(
            "👤 %s\n🆔 <code>%d</code>\n⭐ الخطة: %s\n📁 الملفات: %d / %s\n"
            "👥 دعوت: %d\n🔗 رابط دعوتك: t.me/%s?start=ref_%d"
            % (u["name"], uid, util.fmt_plan(db, u), len(u["files"]),
               ("∞" if db.pro_active(u) else str(max_files)), u.get("refs", 0),
               me.username, uid),
            parse_mode="HTML")
    elif text == util.BTN_INVITE:
        me = await ctx.bot.get_me()
        n = db.state["settings"].get("invites_reward", 5)
        await update.message.reply_text(
            "🔗 رابط دعوتك الخاص:\nt.me/%s?start=ref_%d\n\nكل %d دعوة = هدية أماكن إضافية 🎁\n"
            "دعوت لحد دلوقتي: %d" % (me.username, uid, n, u.get("refs", 0)))
    elif text == util.BTN_GIFT:
        await _gift(update, db, u)
    elif text == util.BTN_PRO:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🐍 Pro بايثون", callback_data="pro:lang:python"),
            InlineKeyboardButton("🐘 Pro PHP", callback_data="pro:lang:php")]])
        await update.message.reply_text(
            "⭐ Pro: ملفات غير محدودة وحجم حتى 20 ميجا.\nاختار خطة اللغة اللي عايزها:",
            reply_markup=kb)


async def _files_menu(update, u):
    if not u["files"]:
        await update.message.reply_text("مفيش ملفات لسه. ارفع من 📤 رفع ملف.")
        return
    rows = []
    for i, f in enumerate(u["files"]):
        star = "⭐ " if u.get("main") == f["name"] else ""
        rows.append([
            InlineKeyboardButton("📄 %s%s" % (star, f["name"]), callback_data="f:no"),
            InlineKeyboardButton("📌 رئيسي", callback_data="f:main:%d" % i),
            InlineKeyboardButton("🗑", callback_data="f:del:%d" % i),
        ])
    await update.message.reply_text("📁 ملفاتك (⭐ = الرئيسي اللي بيشتغل):",
                                    reply_markup=InlineKeyboardMarkup(rows))


async def _gift(update, db, u):
    s = db.state["settings"]
    if not s.get("gift_enabled"):
        await update.message.reply_text("🎁 الهدية متوقفة دلوقتي.")
        return
    now = time.time()
    if now - u.get("last_gift", 0) < 86400:
        left = int((86400 - (now - u["last_gift"])) / 3600) + 1
        await update.message.reply_text("خدت هديتك النهاردة 👍 تعالى بعد %d ساعة." % left)
        return
    u["last_gift"] = int(now)
    amount = int(s.get("gift_amount", 2))
    if s.get("gift_type") == "pro_hours" and db.pro_active(u):
        u["pro_until"] += amount * 3600
        txt = "🎁 هديتك: +%d ساعة Pro!" % amount
    else:
        u["extra_slots"] = u.get("extra_slots", 0) + amount
        u["extra_slots_until"] = max(now, u.get("extra_slots_until", 0)) + 86400
        txt = s.get("gift_text", "🎁 هدية!").format(amount=amount)
    db.mark()
    await update.message.reply_text(txt)
