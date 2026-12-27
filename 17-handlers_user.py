import asyncio
import os
import re
import time

from urllib.parse import quote

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
try:
    from telegram import CopyTextButton
except ImportError:  # PTB build without copy_text
    CopyTextButton = None
from telegram.ext import ContextTypes

import config
import scanner
import cf
import sites
import util
from handlers_owner import ban_and_report, new_user_card, referral_reward
from db import (DEFAULT_WELCOME as DB_DEFAULT_WELCOME, UPLOAD_COST,
                INVITE_REWARD, SITE_COST)

TOKEN_RE = r"^\d{5,}:[A-Za-z0-9_-]{30,}$"
TOKEN_IN_FILE_RE = r"\d{5,}:[A-Za-z0-9_-]{30,}"


def _db(ctx):
    return ctx.bot_data["db"]


def _runner(ctx):
    return ctx.bot_data["runner"]


ABOUT_TEXT = ("بوت استضافة بوتات ومواقع تليجرام.\n"
              "عندنا خطتين: خطة مجانية وخطة Pro مدفوعة.\n\n"
              "الخطة المجانية: 3 ملفات، كل ملف حتى 1 ميجا، وموقع واحد حتى 3 ميجا.\n"
              "خطة Pro: ملفات بلا حدود وحجم حتى 20 ميجا، و5 مواقع حتى 20 ميجا.\n\n"
              "ارفع ملفات بايثون أو PHP، وبعد الفحص هتلاقيها بكلمة files وتشغّلها بنفسك.\n"
              "وكمان ارفع موقع جاهز (zip فيه index.html أو ملف HTML واحد) وتاخد رابط شغال.\n"
              "رفع البوت 5 نقاط، ورفع الموقع 10 نقاط.\n"
              "للمساعدة كلم صاحب البوت.")


async def cmd_about(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user is None:
        return
    await update.message.reply_text(ABOUT_TEXT)


async def _send_review(ctx, db, u, uid, kind, idx, path, fname, extra=""):
    """Send an upload to the owner with accept/reject buttons. True if it went."""
    owner = config.BACKUP_CHAT_ID or db.state.get("owner")
    if not owner:
        print("[review] no owner to review %s" % fname, flush=True)
        return False
    uname = (u.get("username") or "").strip()
    cap = ("مراجعة %s جديد.\n"
           "الاسم: %s\nاليوزر: %s\nالرقم: %s\nالملف: %s\n%s\n\n"
           "قبول = يشتغل، رفض = يترفض ويتبلغ المستخدم."
           % ("بوت" if kind == "f" else "موقع",
              u.get("name") or "بدون اسم",
              ("@" + uname) if uname else "مفيش", uid, fname, extra))
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("قبول", callback_data="rv:ok:%s:%s:%s" % (uid, kind, idx)),
        InlineKeyboardButton("رفض", callback_data="rv:no:%s:%s:%s" % (uid, kind, idx))]])
    try:
        with open(path, "rb") as fh:
            await ctx.bot.send_document(owner, fh, filename=(fname or "upload")[:64],
                                        caption=cap[:1000], reply_markup=kb)
        return True
    except Exception as e:
        print("[review] attach failed: %r" % e, flush=True)
    try:
        await ctx.bot.send_message(owner, cap + "\n(تعذر إرفاق الملف)",
                                   reply_markup=kb)
        return True
    except Exception as e:
        print("[review] send failed: %r" % e, flush=True)
        return False


def _slug_ok(db, slug):
    """Check a site name. Returns (ok, message)."""
    if not (config.SITE_SLUG_MIN <= len(slug) <= config.SITE_SLUG_MAX):
        return False, "الاسم لازم يكون من %d لـ %d حرف." % (
            config.SITE_SLUG_MIN, config.SITE_SLUG_MAX)
    if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", slug):
        return False, ("الاسم بحروف إنجليزي صغيرة وأرقام وشرطة بس، "
                       "ومايبدأش ولا ينتهي بشرطة.")
    if "--" in slug:
        return False, "مفيش شرطتين ورا بعض."
    if slug in config.SITE_SLUG_RESERVED:
        return False, "الاسم ده محجوز عندنا، اختار غيره."
    if sites.find_site_by_slug(db.state, slug)[1]:
        return False, "الاسم ده مستخدم بالفعل، اختار غيره."
    return True, ""


async def _slug_input(update, ctx, db, uid, u, text):
    """The site name the user picked, then ask for the files."""
    slug = (text or "").strip().lower()
    ok, why = _slug_ok(db, slug)
    if not ok:
        ctx.user_data["user_await"] = ("siteslug", 0)
        await update.message.reply_text(why + "\n\nابعت اسم تاني.")
        return
    if cf.enabled():
        try:
            if await cf.project_taken(slug):
                ctx.user_data["user_await"] = ("siteslug", 0)
                await update.message.reply_text(
                    "الاسم ده محجوز على الشبكة. ابعت اسم تاني.")
                return
        except Exception as e:
            print("[slug] check failed: %r" % e, flush=True)
    ctx.user_data["site_slug"] = slug
    ctx.user_data["user_await"] = ("site", 0)
    await update.message.reply_text(
        "تمام. رابط موقعك هيكون: %s.pages.dev\n"
        "دلوقتي ابعت الموقع نفسه (zip أو ملف HTML) كـ Document." % slug,
        reply_markup=util.section_kb())


async def _reply_retry(update, text, **kw):
    """Send a reply, retrying short network failures instead of failing the command."""
    last = None
    for i in range(3):
        try:
            return await update.message.reply_text(text, **kw)
        except Exception as e:
            last = e
            await asyncio.sleep(1.5 * (i + 1))
    raise last


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user is None:
        return
    db = _db(ctx)
    uid = update.effective_user.id
    ref_by = None
    payload = (ctx.args[0] if ctx.args else "").strip()
    if payload.startswith("ref_"):
        payload = payload[4:]  # old links keep working
    if payload.isdigit():
        try:
            ref_by = int(payload)
        except ValueError:
            ref_by = None
        if ref_by == uid:
            ref_by = None  # no self-invites
    u, is_new = db.ensure_user(uid, update.effective_user.full_name,
                               update.effective_user.username, ref_by)
    # get_me() is a network call; doing it on every /start meant one flaky
    # Telegram round trip could kill the whole command. Cache it instead.
    if not db.state.get("bot_username"):
        try:
            me = await ctx.bot.get_me()
            db.state["bot_username"] = me.username
            db.mark()
        except Exception as e:
            print("[start] get_me skipped: %r" % e, flush=True)
    if is_new and db.state["settings"].get("join_notify"):
        try:
            await new_user_card(ctx.bot, db, uid, u, ref_by)
        except Exception as e:
            print("[owner] notify failed: %r" % e, flush=True)
    if u.get("blocked"):
        await update.message.reply_text("حسابك متوقف. كلم صاحب البوت.")
        return
    if (db.state["settings"].get("maintenance")
            and not db.is_admin(uid)):
        await update.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت بيتحدث دلوقتي، جرب تاني بعد شوية.")
        return
    missing = await util.missing_channels(ctx.bot, db, uid)
    if missing:
        await update.message.reply_text("لازم تشترك في القنوات دي الأول:",
                                        reply_markup=util.join_kb(missing))
        return
    plan = "Pro" if db.pro_active(u) else "الخطة المجانية"
    try:
        welcome = db.state["settings"]["welcome"].format(
            name=update.effective_user.first_name or "", id=uid,
            plan=plan, points=u.get("points", 0))
    except (KeyError, IndexError, ValueError):
        welcome = DB_DEFAULT_WELCOME.format(
            name=update.effective_user.first_name or "", id=uid,
            plan=plan, points=u.get("points", 0))
    await _reply_retry(
        update, welcome + "\n\n" + util.menu_hint(db.is_admin(uid)),
        reply_markup=util.main_menu(db.is_admin(uid)))
    if db.is_owner(uid):
        await update.message.reply_text(
            "أنت مالك البوت: رفع الملفات والمواقع بلا حدود، ومفيش خصم نقاط "
            "من رصيدك خالص. التحكم الكامل في لوحة التحكم.")
    if is_new and ref_by:
        await referral_reward(ctx.bot, db, ref_by)


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user is None:
        return
    try:
        await _on_document(update, ctx)
    except Exception as e:
        print("[doc] handler failed: %r" % e, flush=True)
        try:
            await update.message.reply_text(
                "حصل خطأ غير متوقع وأنا بستقبل الملف. جرب تاني، ولو كرر معاك "
                "ابعت الملف تاني بعد شوية.")
        except Exception:
            pass


async def _on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db, runner = _db(ctx), _runner(ctx)
    uid = update.effective_user.id
    u = db.user(uid)
    if not u:
        await update.message.reply_text("ابعت /start الأول عشان نفتح حسابك.")
        return
    if u.get("blocked"):
        return
    if db.state["settings"].get("maintenance") and not db.is_admin(uid):
        await update.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت بيتحدث دلوقتي، جرب تاني بعد شوية.")
        return
    missing = await util.missing_channels(ctx.bot, db, uid)
    if missing:
        await update.message.reply_text("اشترك في القنوات الأول:",
                                        reply_markup=util.join_kb(missing))
        return
    doc = update.message.document
    fname = os.path.basename(doc.file_name or "")
    ua = ctx.user_data.pop("user_await", None)
    low = fname.lower()
    if (ua and ua[0] == "site") or low.endswith((".zip", ".html", ".htm")):
        await _site_upload(update, ctx, db, uid, u, doc)
        return
    lang = util.lang_of(fname)
    if not lang:
        await update.message.reply_text("ابعت ملف بايثون (.py) أو PHP (.php) بس.")
        return
    if db.pro_active(u) and u.get("pro_lang") and lang != u["pro_lang"]:
        await update.message.reply_text(
            "اشتراكك Pro للـ %s بس. للغة التانية كلم المطور."
            % config.LANG_LABEL.get(u["pro_lang"], ""))
        return
    max_files, max_size = db.limits_for(uid, u)
    names = [f["name"] for f in u["files"]]
    if fname not in names and len(u["files"]) >= max_files:
        await update.message.reply_text(
            "وصلت للحد الأقصى (%d ملف). امسح ملف أو اشترك في Pro." % max_files)
        return
    free_upload = db.is_owner(uid) or db.pro_active(u)
    if not free_upload and u.get("points", 0) < UPLOAD_COST:
        await update.message.reply_text(
            "رصيدك مش كفاية: الرفع بيكلّف %d نقطة ومعاك %d.\n"
            "جمّع نقاط من الهدية اليومية أو من رابط الدعوة بتاعك."
            % (UPLOAD_COST, u.get("points", 0)))
        return
    if doc.file_size and doc.file_size > max_size:
        await update.message.reply_text(
            "الملف أكبر من المسموح (%d ميجا)." % (max_size // 1048576))
        return
    msg = await update.message.reply_text("بفحص الملف...")
    same_idx = None
    for i, f in enumerate(u["files"]):
        if f["name"].lower() == fname.lower():
            same_idx = i
            break
    tmp_path = None
    if same_idx is not None:
        tmp_path = os.path.join(util.user_dir(uid), "." + fname + ".new")
    path = await util.download_file(ctx.bot, uid, doc.file_id, fname, dest=tmp_path)
    verdict, reason = ("", "")
    if not db.is_owner(uid):
        verdict, reason = scanner.scan_file(path, fname)
    if verdict:
        await ban_and_report(ctx.bot, db, runner, uid, u, path, fname, reason,
                             ban=(verdict == "ban"))
        try:
            os.remove(path)
        except OSError:
            pass
        if verdict == "ban":
            await msg.edit_text(
                "الملف اتحظّر: فيه كود خطير، وماتخزنش وماشتغلش.\n"
                "الحساب اتوقف وبلغنا صاحب البوت بالملف.")
        else:
            await msg.edit_text(
                "الملف ماترفعش: فيه استدعاء خطير (%s).\n"
                "شيله من الكود وارفع تاني، وحسابك شغال عادي." % reason)
        return
    ok, out = await _syntax_check(path, lang)
    if not ok:
        try:
            os.remove(path)
        except OSError:
            pass
        await msg.edit_text("في خطأ في الملف:\n<code>%s</code>" % out[-1500:],
                            parse_mode="HTML")
        return
    if same_idx is not None:
        old = u["files"][same_idx]
        ctx.user_data["replace"] = {"name": old["name"], "tmp": path,
                                    "file_id": doc.file_id,
                                    "size": doc.file_size or 0,
                                    "lang": lang, "idx": same_idx}
        import html as _h
        running = runner.is_running(uid, old["name"])
        added = old.get("added") or 0
        try:
            added_txt = time.strftime("%Y-%m-%d", time.localtime(added)) if added else "—"
        except (ValueError, OSError):
            added_txt = "—"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("استبدال", callback_data="f:replace"),
            InlineKeyboardButton("إلغاء", callback_data="f:replacecancel")]])
        await msg.edit_text(
            "الملف ده عندك بالفعل: <b>%s</b>\n"
            "اللغة: %s\nاتضاف: %s\nالحجم: من %s لـ %s\nالحالة دلوقتي: %s\n\n"
            "لو استبدلته، النسخة الجديدة بتحل مكان القديمة في نفس المكان، "
            "وبتفضل نفس الإعدادات: التوكن وتاريخ الإضافة."
            % (_h.escape(old["name"], quote=False),
               "PHP" if lang == "php" else "بايثون", added_txt,
               util.fmt_size(old.get("size") or 0),
               util.fmt_size(doc.file_size or 0),
               "شغال" if running else "متوقف"),
            parse_mode="HTML", reply_markup=kb)
        return
    meta = {"name": fname, "file_id": doc.file_id, "lang": lang,
            "size": doc.file_size or 0, "added": int(time.time()),
            "running": False, "token": None, "review": "approved",
            "paid_points": 0}
    note = ""
    if fname in names:
        old = u["files"][names.index(fname)]
        # Keep the stored token honest: if the new copy carries its own token,
        # that one wins over whatever the previous version had.
        meta["token"] = runner.extract_token(path) or old.get("token")
        meta["added"] = old.get("added", meta["added"])
        if runner.is_running(uid, fname):
            await runner.stop(uid, fname)
            note = "\nالنسخة القديمة كانت شغالة واتوقفت. شغّل الملف تاني بكلمة files."
        u["files"][names.index(fname)] = meta
    else:
        u["files"].append(meta)
    cost_note = ""
    if db.is_owner(uid):
        cost_note = "\nأنت المالك: مفيش خصم نقاط ورفع بلا حدود."
    elif db.pro_active(u):
        cost_note = "\nاشتراك البوتات Pro: مفيش خصم نقاط."
    else:
        u["points"] = u.get("points", 0) - UPLOAD_COST
        cost_note = "\nاتخصم %d نقطة، رصيدك دلوقتي: %d" % (UPLOAD_COST, u["points"])
    if config.REVIEW_UPLOADS and not db.is_owner(uid):
        meta["review"] = "pending"
        meta["paid_points"] = 0 if db.pro_active(u) else UPLOAD_COST
    db.mark()
    if meta.get("review") == "pending":
        idx_now = u["files"].index(meta)
        await _send_review(ctx, db, u, uid, "f", idx_now, path, fname,
                           "الفحص الآلي سليم.")
        await msg.edit_text(
            "ملفك في المراجعة.\nالملف: %s%s\n"
            "هنبلغك أول ما يتراجع، وبعدها تقدر تشغّله بكلمة files."
            % (fname, cost_note))
        return
    await msg.edit_text("الملف سليم واترفع: %s%s%s\nمش هيشتغل لوحده - شغّله بكلمة files."
                        % (fname, note, cost_note))
    await send_files_list(update.message, db, runner, uid, u)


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


async def _sites_section(update, ctx, db, uid, u):
    """Website section: list of the user's sites with links and controls."""
    is_owner = db.is_owner(uid)
    is_pro = db.site_active(u) or is_owner
    max_sites, max_bytes = sites.limits(is_pro, is_owner)
    own = u.get("sites", [])
    rows = []
    blocks = []
    for s in own:
        link = sites.public_url(uid, s)
        blocks.append("%s (%s)\n%s" % (s["name"],
                                        "PHP" if s["kind"] == "php" else "HTML",
                                        link))
        rows.append([InlineKeyboardButton("فتح: %s" % s["name"][:18], url=link)])
        row = []
        try:
            row.append(InlineKeyboardButton("نسخ الرابط",
                                            copy_text=CopyTextButton(text=link)))
        except (TypeError, NameError):
            row.append(InlineKeyboardButton("نسخ الرابط",
                                            callback_data="site:link:%s" % s["id"]))
        row.append(InlineKeyboardButton("حذف: %s" % s["name"][:14],
                                        callback_data="site:del:%s" % s["id"]))
        rows.append(row)
    if not max_sites or len(own) < max_sites:
        rows.insert(0, [InlineKeyboardButton("رفع موقع جديد",
                                             callback_data="site:new")])
    if is_owner:
        cost = "أنت المالك: رفع المواقع بلا حدود ومفيش خصم نقاط."
    elif db.site_active(u):
        cost = "اشتراك استضافة المواقع: مفيش خصم نقاط."
    else:
        cost = "رفع الموقع بيكلّف %d نقطة، ورصيدك %d." % (SITE_COST, u.get("points", 0))
    cap = ("من %d" % max_sites) if max_sites else "بلا حد"
    if blocks:
        txt = ("مواقعك (%d %s):\n\n%s\n\n%s"
               % (len(own), cap, "\n\n".join(blocks), cost))
    else:
        txt = ("مفيش مواقع لسه. اضغط رفع موقع جديد.\n\n"
               "ارفع ملف zip فيه index.html، أو ملف HTML واحد.\n"
               "الحد: %s موقع وحجم حتى %d ميجا.\n%s"
               % (cap, max_bytes // 1048576, cost))
    await update.message.reply_text(txt, reply_markup=util.section_kb())
    if rows:
        await update.message.reply_text("التحكم:",
                                        reply_markup=InlineKeyboardMarkup(rows))


async def _site_upload(update, ctx, db, uid, u, doc):
    import zipfile
    slug = (ctx.user_data.pop("site_slug", None) or "").strip().lower() or None
    fname = os.path.basename(doc.file_name or "")
    low = fname.lower()
    if not (low.endswith(".zip") or low.endswith(".html") or low.endswith(".htm")):
        await update.message.reply_text(
            "ابعت الموقع كملف zip أو ملف HTML واحد.")
        return
    is_owner = db.is_owner(uid)
    is_pro = db.site_active(u) or is_owner
    max_bytes = sites.limits(is_pro, is_owner)[1]
    ok, msg = sites.validate_upload(u, is_pro, doc.file_size, is_owner)
    if not ok:
        await update.message.reply_text(msg)
        return
    free_site = is_owner or db.site_active(u)
    if not free_site and u.get("points", 0) < SITE_COST:
        await update.message.reply_text(
            "رصيدك مش كفاية: رفع الموقع بيكلّف %d نقطة ومعاك %d.\n"
            "جمّع نقاط من الهدية اليومية أو من رابط الدعوة بتاعك."
            % (SITE_COST, u.get("points", 0)))
        return
    status = await update.message.reply_text("برفع الموقع...")
    path = await util.download_file(ctx.bot, uid, doc.file_id, fname)
    if db.is_owner(uid):
        verdict, reason, shown = "", "", fname
    elif low.endswith(".zip"):
        verdict, reason, member = scanner.scan_zip(path)
        shown = "%s (%s)" % (fname, member) if member else fname
    else:
        verdict, reason = scanner.scan_file(path, fname)
        shown = fname
    if verdict:
        await ban_and_report(ctx.bot, db, ctx.bot_data.get("runner"), uid, u,
                             path, shown, reason, ban=(verdict == "ban"))
        try:
            os.remove(path)
        except OSError:
            pass
        if verdict == "ban":
            await status.edit_text(
                "الموقع اتحظّر: فيه كود خطير، وماتخزنش وماشتغلش.\n"
                "الحساب اتوقف وبلغنا صاحب البوت بالملف.")
        else:
            await status.edit_text(
                "الموقع ماترفعش: فيه استدعاء خطير (%s).\n"
                "عدّله وارفع تاني، وحسابك شغال عادي." % reason)
        return
    name = fname.rsplit(".", 1)[0]
    try:
        if low.endswith(".zip"):
            site = sites.install_site(db.state, u, uid, path, name,
                                      doc.file_size, max_bytes, slug=slug)
        else:
            site = sites.install_html(db.state, u, uid, path, name,
                                      doc.file_size, slug=slug)
    except Exception as e:
        await status.edit_text("الملف مش صالح كموقع: %s" % str(e)[:120])
        return
    if not sites.has_index(uid, site):
        sites.remove_site(u, uid, site["id"])
        await status.edit_text(
            "الملف مرفوع بس مفيهوش index.html ولا index.php، فالموقع مش هيفتح.\n"
            "ضيف index.html في أول المجلد وارفع تاني. ماتخصمش منك نقاط.")
        return
    if config.REVIEW_UPLOADS and not is_owner:
        # The site is stored and backed up, but it does not go live and it does
        # not run on this server until the owner says yes.
        site["review"] = "pending"
        site["paid_points"] = 0 if db.site_active(u) else SITE_COST
        if not (is_owner or db.site_active(u)):
            u["points"] = u.get("points", 0) - SITE_COST
        db.mark()
        zpath = path
        if not low.endswith(".zip"):
            zpath = path + ".zip"
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(path, "index.html")
        await _send_review(ctx, db, u, uid, "s", site["id"], zpath,
                           os.path.basename(zpath),
                           "النوع: %s\nالاسم المطلوب: %s.pages.dev"
                           % ("PHP" if site["kind"] == "php" else "HTML",
                              site.get("slug") or "-"))
        await status.edit_text(
            "موقعك في المراجعة.\n"
            "الرابط بعد الموافقة: %s\n"
            "هنبلغك أول ما يتراجع." % (
                (site.get("slug") + ".pages.dev") if site.get("slug")
                else "رابط مؤقت"))
        return
    if site["kind"] == "static":
        if not cf.enabled():
            sites.remove_site(u, uid, site["id"])
            await status.edit_text(
                "استضافة المواقع مش متاحة دلوقتي، وماتخصمش منك نقاط.\n"
                "جرب تاني بعد شوية.")
            return
        try:
            count = await cf.count_projects()
        except Exception:
            count = -1
        if count >= config.SITE_ACCOUNT_GUARD:
            sites.remove_site(u, uid, site["id"])
            await status.edit_text(
                "الاستضافة وصلت للحد الأقصى من المواقع دلوقتي.\n"
                "الملف ماتخزنش وماتخصمش منك حاجة، وبلغنا صاحب البوت.")
            for _oid in config.OWNER_IDS:
                try:
                    await ctx.bot.send_message(
                        _oid, "تنبيه: مواقع Cloudflare وصلت %d مشروع، "
                              "وقفنا قبول مواقع جديدة." % count,
                        disable_notification=False)
                except Exception:
                    pass
            return
        await status.edit_text("برفع الموقع على الشبكة...")
        try:
            project = cf.project_name(uid, site["id"], site.get("slug"))
            url, nfiles = await cf.deploy(
                sites.user_site_dir(uid, site["id"]), project)
        except Exception as e:
            sites.remove_site(u, uid, site["id"])
            await status.edit_text(
                "الموقع ماترفعش على الشبكة: %s\nماتخصمش منك نقاط، جرب تاني."
                % str(e)[:120])
            return
        site["url"] = url
        site["cf_project"] = project
        site["files"] = nfiles
    backup_path = path
    if not low.endswith(".zip"):
        backup_path = path + ".zip"
        with zipfile.ZipFile(backup_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(path, "index.html")
    try:
        with open(backup_path, "rb") as fh:
            sent = await ctx.bot.send_document(
                config.BACKUP_CHAT_ID, fh,
                filename="site-%s-%s.zip" % (uid, site["id"]),
                disable_notification=True)
        site["zip_file_id"] = sent.document.file_id
    except Exception as e:
        print("[sites] backup failed: %r" % e, flush=True)
    cost_note = ""
    if is_owner:
        cost_note = "\nأنت المالك: مفيش خصم نقاط ورفع بلا حدود."
    elif db.site_active(u):
        cost_note = "\nاشتراك استضافة المواقع: مفيش خصم نقاط."
    else:
        u["points"] = u.get("points", 0) - SITE_COST
        cost_note = "\nاتخصم %d نقطة، رصيدك دلوقتي: %d" % (SITE_COST, u["points"])
    db.mark()
    link = sites.public_url(uid, site)
    share = "https://t.me/share/url?url=%s&text=%s" % (
        quote(link, safe=""), quote("شوف الموقع اللي عملته", safe=""))
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("فتح الموقع", url=link)],
                               [InlineKeyboardButton("مشاركة الرابط", url=share)]])
    await status.edit_text(
        "الموقع اترفع واشتغل.\nالنوع: %s\nالرابط:\n%s%s"
        % ("PHP" if site["kind"] == "php" else "HTML", link, cost_note),
        reply_markup=kb)


async def send_files_list(msg, db, runner, uid, u):
    if not u["files"]:
        await msg.reply_text("مفيش ملفات لسه. ارفع ملف بكلمة upload.")
        return
    max_files, _ = db.limits_for(uid, u)
    await msg.reply_text(
        "ملفاتك (%d/%s) - دوس على أي ملف للتحكم فيه:"
        % (len(u["files"]), "∞" if db.pro_active(u) or db.is_owner(uid) else str(max_files)),
        reply_markup=util.files_kb(u, runner, uid))


async def _token_input(update, ctx, db, runner, uid, u, idx, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("الملف ده مش موجود دلوقتي.")
        return
    menu_btns = {util.BTN_MENU, util.BTN_UPLOAD, util.BTN_FILES, util.BTN_PRO,
                 util.BTN_GIFT, util.BTN_INVITE, util.BTN_ACCOUNT,
                 util.BTN_PANEL, util.BTN_TIPS, util.BTN_BACK, util.BTN_SITES}
    if text in ("الغاء", "إلغاء", util.BTN_CANCEL) or util.norm(text) in menu_btns:
        await update.message.reply_text("اتلغى تغيير التوكن.")
        return
    if not re.match(TOKEN_RE, text):
        ctx.user_data["user_await"] = ("token", idx)
        await update.message.reply_text(
            "التوكن ده شكله غلط. ابعت توكن البوت زي ما BotFather دهولك"
            "(أرقام:حروف)، أو ابعت كلمة الغاء للإلغاء.")
        return
    meta["token"] = text
    path = os.path.join(util.user_dir(uid), meta["name"])
    replaced = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            src = f.read()
        found = set(re.findall(TOKEN_IN_FILE_RE, src))
        if len(found) == 1:
            with open(path, "w", encoding="utf-8") as f:
                f.write(src.replace(found.pop(), text))
            replaced = True
    except OSError:
        pass
    db.mark()
    reply = "اتسجل التوكن الجديد."
    if replaced:
        reply += "واتغيّر جوه الملف نفسه."
    else:
        reply += "هيتبعت للبوت بتاعك كمتغير بيئة BOT_TOKEN وقت التشغيل."
    if runner.is_running(uid, meta["name"]):
        await runner.stop(uid, meta["name"])
        ok, msg2 = await runner.start(uid, meta["name"], path, meta["lang"],
                                      meta.get("token"),
                                      env_vars=meta.get("env"))
        meta["running"] = ok
        db.mark()
        reply += "\n" + msg2
    await update.message.reply_text(reply)


_AR_TO_ASCII = {ord(c): str(i) for i, c in enumerate(
    "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669")}


async def _users_input(update, ctx, db, runner, uid, u, idx, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("الملف مش موجود.")
        return
    raw = (text or "").strip().translate(_AR_TO_ASCII)
    raw = raw.replace(",", "").replace("\u066c", "").replace(" ", "")
    if not raw.isdigit():
        await update.message.reply_text(
            "محتاج رقم صحيح. مثال: 115\n"
            "ولو عايز ترجع للعدّ التلقائي، افتح لوحة الملف واضغط "
            "«رجوع للعدّ التلقائي».")
        return
    n = int(raw)
    if n > 100000000:
        await update.message.reply_text("الرقم كبير أوي. ابعت رقم أصغر.")
        return
    meta["users_manual"] = n
    db.mark()
    await update.message.reply_text(
        "تمام، %s هيعرض «%s»."
        % (meta["name"], util.users_primary(uid, meta["name"], meta)[0]),
        reply_markup=util.section_kb())


_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")


async def _env_input(update, ctx, db, runner, uid, u, idx, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("الملف مش موجود.")
        return
    raw = text.strip()
    if "=" not in raw:
        await update.message.reply_text(
            "الصيغة لازم تكون NAME=VALUE. مثال: API_KEY=abc123\n"
            "جرب تاني.")
        return
    key, _, val = raw.partition("=")
    key, val = key.strip(), val.strip()
    if not _ENV_KEY.match(key):
        await update.message.reply_text(
            "اسم المتغير لازم يبدأ بحرف أو _ ويكون حروف إنجليزي وأرقام و _ بس.\n"
            "مثال: API_KEY")
        return
    env = meta.setdefault("env", {})
    if key not in env and len(env) >= 20:
        await update.message.reply_text("وصلت لحد 20 متغير للملف الواحد.")
        return
    env[key] = val[:2000]
    db.mark()
    try:
        await update.message.delete()
    except Exception:
        pass
    running = runner.is_running(uid, meta["name"])
    kb = None
    if running:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("إعادة تشغيل عشان يقرأها",
                                 callback_data="f:restart:%d" % idx)]])
    await update.message.reply_text(
        "اتحفظ المتغير %s في %s.\n%s"
        % (key, meta["name"],
           "البوت شغال دلوقتي، فلازم تعيد تشغيله عشان يقرا المتغير الجديد."
           if running else "هيتقرأ أول ما تشغّل البوت."),
        reply_markup=kb)


_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


async def _sched_input(update, ctx, db, runner, uid, u, idx, which, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("الملف مش موجود.")
        return
    t = text.strip().replace("\u0660", "0")
    m = _TIME_RE.match(t)
    if not m:
        await update.message.reply_text(
            "الوقت لازم يكون بالشكل HH:MM زي 07:30 أو 23:00. جرب تاني.")
        return
    hhmm = "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
    sc = meta.setdefault("sched", {})
    sc[which] = hhmm
    db.mark()
    label = "التشغيل" if which == "on" else "الإيقاف"
    await update.message.reply_text(
        "تمام، وقت %s لـ %s بقى %s بتوقيت مصر.\n"
        "التشغيل: %s\nالإيقاف: %s"
        % (label, meta["name"], hhmm,
           sc.get("on") or "مش محدد", sc.get("off") or "مش محدد"),
        reply_markup=util.section_kb())


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user is None:
        return
    db, runner = _db(ctx), _runner(ctx)
    uid = update.effective_user.id
    u = db.user(uid)
    if not u:
        await update.message.reply_text("ابعت /start الأول عشان نفتح حسابك.")
        return
    if u.get("blocked"):
        return
    if (db.state["settings"].get("maintenance")
            and not db.is_admin(uid)):
        await update.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت بيتحدث دلوقتي، جرب تاني بعد شوية.")
        return
    text = (update.message.text or "").strip()
    word = util.norm(text)

    ua = ctx.user_data.pop("user_await", None)
    if ua and (word == util.BTN_CANCEL
               or (word in (util.BTN_MENU, util.BTN_BACK) and ua[0] != "env")):
        await update.message.reply_text(
            util.menu_hint(db.is_admin(uid)),
            reply_markup=util.main_menu(db.is_admin(uid)))
        return
    if ua and ua[0] == "token":
        await _token_input(update, ctx, db, runner, uid, u, ua[1], text)
        return
    if ua and ua[0] == "uset":
        await _users_input(update, ctx, db, runner, uid, u, ua[1], text)
        return
    if ua and ua[0] == "env":
        await _env_input(update, ctx, db, runner, uid, u, ua[1], text)
        return
    if ua and ua[0] == "sched":
        await _sched_input(update, ctx, db, runner, uid, u, ua[1], ua[2], text)
        return
    if ua and ua[0] == "useful":
        await _useful_input(update, ctx, db, uid, text)
        return
    if ua and ua[0] == "usefulch":
        await _channel_input(update, ctx, db, uid, text)
        return
    if ua and ua[0] == "site":
        ctx.user_data["user_await"] = ("siteslug", 0)
        await update.message.reply_text(
            "اكتب اسم الموقع الأول: حروف إنجليزي صغيرة وأرقام وشرطة، "
            "من %d لـ %d حرف.\n"
            "الرابط هيبقى <الاسم>.pages.dev، مثال: ahmed-news"
            % (config.SITE_SLUG_MIN, config.SITE_SLUG_MAX),
            reply_markup=util.section_kb())
        return
    if ua and ua[0] == "siteslug":
        await _slug_input(update, ctx, db, uid, u, text)
        return

    if word == util.BTN_BACK and db.is_admin(uid):
        return  # the owner's panel handler answers this one
    if word in (util.BTN_MENU, util.BTN_BACK):
        await update.message.reply_text(
            util.menu_hint(db.is_admin(uid)),
            reply_markup=util.main_menu(db.is_admin(uid)))
        return
    if word == util.BTN_TIPS:
        await update.message.reply_text(
            "نصائح مهمة عشان البوت بتاعك يفضل شغال:\n"
            "1) لو بتستخدم مكتبة طلبات خام زي urllib، خلي مهلة الـ long-poll "
            "قصيرة (10 ثواني) - المهالات الطويلة ممكن تنقطع على السيرفر.\n"
            "2) سجّل توكن البوت بتاعك من زرار تغيير التوكن عشان يتفضل محفوظ.\n"
            "3) راقب السجلات من زرار السجلات أول بأول - أي خطأ هيظهر هناك.\n"
            "4) البوت بيتعاد تشغيله لوحده لو وقع - هيوصلك إشعار بده.\n"
            "5) حمّل نسخة من ملفك كل شوية من زرار تحميل نسخة.",
            reply_markup=util.section_kb())
        return
    if word == util.BTN_USEFUL:
        bots = db.state["settings"].get("useful_bots") or []
        await update.message.reply_text(
            util.useful_text(bots, db.is_admin(uid)),
            reply_markup=util.useful_kb(bots, db.is_admin(uid)))
        return
    if word == util.BTN_CHANNELS:
        chs = db.state["settings"].get("useful_channels") or []
        await update.message.reply_text(
            util.channels_text(chs, db.is_admin(uid)),
            reply_markup=util.channels_kb(chs, db.is_admin(uid)))
        return
    if word == util.BTN_UPLOAD:
        await update.message.reply_text(
            "عايز ترفع إيه؟\n\n"
            "بوت: ملف بايثون (.py) أو PHP (.php) هيتفحص وبعدها تشغّله من كلمة files (5 نقاط).\n"
            "موقع: ملف zip فيه index.html أو ملف HTML واحد، وهيديك رابط جاهز (10 نقاط).",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("رفع بوت", callback_data="up:bot"),
                InlineKeyboardButton("رفع موقع", callback_data="site:new")]]))
    elif word == util.BTN_FILES:
        await update.message.reply_text("ملفاتي",
                                        reply_markup=util.section_kb())
        await send_files_list(update.message, db, runner, uid, u)
    elif word == util.BTN_SITES:
        await _sites_section(update, ctx, db, uid, u)
    elif word == util.BTN_ACCOUNT:
        max_files, max_size = db.limits_for(uid, u)
        me = await ctx.bot.get_me()
        running = sum(1 for f in u["files"] if runner.is_running(uid, f["name"]))
        await update.message.reply_text(
            "الاسم: %s\nالرقم (ID): <code>%d</code>\n"
            "اشتراك البوتات: %s\nاشتراك المواقع: %s\n"
            "النقاط: %d\n"
            "الملفات: %d / %s (شغالة دلوقتي: %d)\n"
            "المواقع: %d\n"
            "دعوت: %d\nرابط دعوتك: https://t.me/%s?start=%d"
            % (u["name"], uid, util.fmt_plan(db, u), util.fmt_site_plan(db, u),
               u.get("points", 0),
               len(u["files"]),
               ("∞" if db.pro_active(u) or db.is_owner(uid) else str(max_files)), running,
               len(u.get("sites", [])),
               u.get("refs", 0), me.username, uid),
            parse_mode="HTML", reply_markup=util.section_kb())
    elif word == util.BTN_INVITE:
        me = await ctx.bot.get_me()
        link = "https://t.me/%s?start=%d" % (me.username, uid)
        share = "https://t.me/share/url?url=%s&text=%s" % (
            quote(link, safe=""),
            quote("بوت استضافة بوتات تليجرام: ارفع بوتك وشغّله من غير سيرفر", safe=""))
        rows = []
        try:
            rows.append([InlineKeyboardButton(
                "نسخ الرابط", copy_text=CopyTextButton(text=link))])
        except (TypeError, NameError):
            pass
        rows.append([InlineKeyboardButton("مشاركة الرابط", url=share)])
        await update.message.reply_text(
            "رابط دعوتك الخاص:\n%s\n\nكل دعوة ناجحة = %d نقطة هدية.\n"
            "دعوت لحد دلوقتي: %d" % (link, INVITE_REWARD, u.get("refs", 0)),
            reply_markup=InlineKeyboardMarkup(rows))
    elif word == util.BTN_GIFT:
        await _gift(update, db, u)
    elif word == util.BTN_PRO:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("اشتراك بوتات (بايثون / PHP)",
                                  callback_data="pro:bots")],
            [InlineKeyboardButton("اشتراك استضافة مواقع",
                                  callback_data="pro:site")]])
        await update.message.reply_text("الاشتراكات",
                                        reply_markup=util.section_kb())
        await update.message.reply_text(
            "عندنا اشتراكين منفصلين، كل واحد بمدة وتاريخ انتهاء لوحده:\n"
            "1) اشتراك بوتات: ملفات بلا حدود وحجم حتى 20 ميجا.\n"
            "2) اشتراك استضافة مواقع: 5 مواقع وحجم الموقع حتى 20 ميجا.\n\n"
            "اختار اللي يناسبك:",
            reply_markup=kb)
    elif not db.is_admin(uid):
        await update.message.reply_text(
            "مش فاهم الطلب.\nابعت كلمة من الكلمات دي:\n"
            + util.menu_hint(False)
            + "\nأو /start لو القايمة مش ظاهرة.",
            reply_markup=util.main_menu(False))


USEFUL_MAX = 50


async def _useful_input(update, ctx, db, uid, text):
    """The owner sends one bot username after pressing «إضافة بوت»."""
    if not db.is_admin(uid):
        await update.message.reply_text("البوتات المفيدة بيديرها المالك بس.")
        return
    if util.norm(text) in (util.MENU_WORDS + [util.BTN_MENU, util.BTN_BACK,
                                              util.BTN_PANEL]):
        await update.message.reply_text(
            "اتلغى. مفيش حاجة اتضافت.",
            reply_markup=util.main_menu(True))
        return
    uname = util.parse_username(text)
    if not uname:
        ctx.user_data["user_await"] = ("useful", 0)
        await update.message.reply_text(
            "اليوزر ده شكله غلط. ابعت يوزر البوت زي @MyBot أو https://t.me/MyBot، "
            "أو ابعت cancel للإلغاء.")
        return
    s = db.state["settings"]
    bots = s.setdefault("useful_bots", [])
    if any((b.get("username") or "").lower() == uname.lower() for b in bots):
        await update.message.reply_text("البوت ده مضاف أصلاً: @%s" % uname,
                                        reply_markup=util.main_menu(True))
        return
    if len(bots) >= USEFUL_MAX:
        await update.message.reply_text(
            "القايمة وصلت الحد (%d بوت). شيل واحد قبل ما تضيف." % USEFUL_MAX,
            reply_markup=util.main_menu(True))
        return
    title = None
    try:
        chat = await ctx.bot.get_chat("@" + uname)
        title = getattr(chat, "title", None) or getattr(chat, "first_name", None)
    except Exception:
        pass
    bots.append({"username": uname, "title": title or ("@" + uname),
                 "added": int(time.time()), "by": uid})
    db.mark()
    await update.message.reply_text("اتضاف: @%s" % uname,
                                    reply_markup=util.main_menu(True))
    await update.message.reply_text(util.useful_text(bots, True),
                                    reply_markup=util.useful_kb(bots, True))


def _next_cid(chs):
    return max([int(c.get("cid") or 0) for c in chs] + [0]) + 1


async def _channel_input(update, ctx, db, uid, text):
    """The owner sends one channel link after pressing «إضافة قناة»."""
    if not db.is_admin(uid):
        await update.message.reply_text("القنوات المفيدة بيديرها المالك بس.")
        return
    if util.norm(text) in (util.MENU_WORDS + [util.BTN_MENU, util.BTN_BACK,
                                              util.BTN_PANEL]):
        await update.message.reply_text(
            "اتلغى. مفيش حاجة اتضافت.", reply_markup=util.main_menu(True))
        return
    url = util.parse_channel_link(text)
    if not url:
        ctx.user_data["user_await"] = ("usefulch", 0)
        await update.message.reply_text(
            "اللينك ده شكله غلط. ابعت لينك القناة زي https://t.me/mychannel "
            "أو لينك دعوة زي https://t.me/+xxxxxxxx، أو ابعت cancel للإلغاء.")
        return
    s = db.state["settings"]
    chs = s.setdefault("useful_channels", [])
    if any((c.get("url") or "") == url for c in chs):
        await update.message.reply_text("القناة دي مضافة أصلاً.",
                                        reply_markup=util.main_menu(True))
        return
    if len(chs) >= USEFUL_MAX:
        await update.message.reply_text(
            "القايمة وصلت الحد (%d قناة). شيل واحدة قبل ما تضيف." % USEFUL_MAX,
            reply_markup=util.main_menu(True))
        return
    cid = _next_cid(chs)
    title = None
    name = util.channel_name(url)
    if name:
        try:
            chat = await ctx.bot.get_chat("@" + name)
            title = getattr(chat, "title", None) or ("@" + name)
        except Exception:
            title = "@" + name
    if not title:
        title = "قناة دعوة %d" % cid
    chs.append({"cid": cid, "url": url, "title": title,
                "added": int(time.time()), "by": uid})
    db.mark()
    await update.message.reply_text("اتضافت: %s" % title,
                                    reply_markup=util.main_menu(True))
    await update.message.reply_text(util.channels_text(chs, True),
                                    reply_markup=util.channels_kb(chs, True))


async def _gift(update, db, u):
    s = db.state["settings"]
    if not s.get("gift_enabled"):
        await update.message.reply_text("الهدية متوقفة دلوقتي.",
                                        reply_markup=util.section_kb())
        return
    now = time.time()
    if now - u.get("last_gift", 0) < 86400:
        left = int((86400 - (now - u["last_gift"])) / 3600) + 1
        await update.message.reply_text("خدت هديتك النهاردة. تعالى بعد %d ساعة." % left,
                                        reply_markup=util.section_kb())
        return
    u["last_gift"] = int(now)
    amount = int(s.get("gift_amount", 5))
    u["points"] = u.get("points", 0) + amount
    txt = s.get("gift_text", "هدية اليوم: {amount} نقطة").format(amount=amount)
    txt += "\nرصيدك دلوقتي: %d نقطة" % u["points"]
    db.mark()
    await update.message.reply_text(txt, reply_markup=util.section_kb())
