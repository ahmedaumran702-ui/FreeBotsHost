import asyncio
import io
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
import ai
import cf
import sites
import util
from runner import extract_token
from handlers_owner import ban_and_report, new_user_card, referral_reward
from db import (DEFAULT_WELCOME as DB_DEFAULT_WELCOME, UPLOAD_COST,
                INVITE_REWARD, SITE_COST)

PRO_PAGE = (
    "خطة Pro في UltraHost\n\n"
    "الخطة المجانية الحالية: 3 ملفات بحجم 1 ميجا للملف، وموقع واحد بحجم 3 ميجا، "
    "و30 رسالة ذكاء اصطناعي يوميًا.\n\n"
    "ما تحصل عليه مع Pro:\n"
    "• البوتات: عدد بلا حدود بدل 3 ملفات.\n"
    "• حجم الملف: حتى 20 ميجا بدل 1 ميجا.\n"
    "• ذاكرة تشغيل أكبر للبوت: 300 ميجا بدل 120 ميجا.\n"
    "• الذكاء الاصطناعي: 100 رسالة يوميًا بدل 30.\n"
    "• استضافة المواقع: 5 مواقع بحجم 20 ميجا للموقع بدل موقع واحد بحجم 3 ميجا، مع دعم PHP.\n"
    "• مدة مستقلة لكل اشتراك، وتنبيه قبل الانتهاء.\n"
    "• تفعيل فوري من الإدارة مع إشعار لك عند التفعيل.\n\n"
    "الاشتراكان منفصلان: Pro للبوتات، وPro لاستضافة المواقع. "
    "التفعيل يتم من المطور في دقائق."
)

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
              "ارفع ملفات بايثون أو PHP، وبعد الفحص ستجدها بكلمة files وتشغّلها بنفسك.\n"
              "وأيضًا ارفع موقع جاهز (zip يحتوي على index.html أو ملف HTML واحد) وتحصل على رابط يعمل.\n"
              "رفع البوت 5 نقاط، ورفع الموقع 10 نقاط.\n"
              "للمساعدة تواصل مع صاحب البوت.")


async def cmd_about(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user is None:
        return
    await update.message.reply_text(ABOUT_TEXT)


def _slug_ok(db, slug):
    """Check a site name. Returns (ok, message)."""
    if not (config.SITE_SLUG_MIN <= len(slug) <= config.SITE_SLUG_MAX):
        return False, "الاسم لازم يكون من %d لـ %d حرف." % (
            config.SITE_SLUG_MIN, config.SITE_SLUG_MAX)
    if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", slug):
        return False, ("الاسم بحروف إنجليزي صغيرة وأرقام وشرطة فقط، "
                       "ومايبدأش ولا ينتهي بشرطة.")
    if "--" in slug:
        return False, "لا يوجد شرطتين ورا بعض."
    if slug in config.SITE_SLUG_RESERVED:
        return False, "هذا الاسم محجوز عندنا، اختر غيره."
    if sites.find_site_by_slug(db.state, slug)[1]:
        return False, "هذا الاسم مستخدم بالفعل، اختر غيره."
    return True, ""


async def _slug_input(update, ctx, db, uid, u, text):
    """The site name the user picked, then ask for the files."""
    slug = (text or "").strip().lower()
    ok, why = _slug_ok(db, slug)
    if not ok:
        ctx.user_data["user_await"] = ("siteslug", 0)
        await update.message.reply_text(why + "\n\nأرسل اسمًا آخر.")
        return
    if cf.enabled():
        try:
            if await cf.project_taken(slug):
                ctx.user_data["user_await"] = ("siteslug", 0)
                await update.message.reply_text(
                    "هذا الاسم محجوز على الشبكة. أرسل اسمًا آخر.")
                return
        except Exception as e:
            print("[slug] check failed: %r" % e, flush=True)
    ctx.user_data["site_slug"] = slug
    ctx.user_data["user_await"] = ("site", 0)
    await update.message.reply_text(
        "تمام. رابط موقعك هيكون: %s.pages.dev\n"
        "الآن أرسل الموقع نفسه (zip أو ملف HTML) كـ Document." % slug,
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
        await update.message.reply_text("حسابك متوقف. تواصل مع صاحب البوت.")
        return
    if (db.state["settings"].get("maintenance")
            and not db.is_admin(uid)):
        await update.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت قيد التحديث الآن، حاول مرة أخرى بعد قليلًا.")
        return
    missing = await util.missing_channels(ctx.bot, db, uid)
    if missing:
        await update.message.reply_text("لازم تشترك في هذه القنوات الأول:",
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
            "أنت صاحب البوت: رفع الملفات والمواقع بلا حدود، ولا يوجد خصم نقاط "
            "من رصيدك إطلاقًا. التحكم الكامل في لوحة التحكم.")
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
                "حصل خطأ غير متوقع وأنا أستقبل الملف. حاول مرة أخرى، وإذا كرر معك "
                "أرسل الملف مرة أخرى بعد قليل.")
        except Exception:
            pass


async def _on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db, runner = _db(ctx), _runner(ctx)
    uid = update.effective_user.id
    u = db.user(uid)
    if not u:
        await update.message.reply_text("أرسل /start الأول لكي نفتح حسابك.")
        return
    if u.get("blocked"):
        return
    if db.state["settings"].get("maintenance") and not db.is_admin(uid):
        await update.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت قيد التحديث الآن، حاول مرة أخرى بعد قليلًا.")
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
    if (ua and ua[0] == "site") or low.endswith((".html", ".htm")):
        await _site_upload(update, ctx, db, uid, u, doc)
        return
    if low.endswith(".zip"):
        await _bot_zip_upload(update, ctx, db, uid, u, doc, fname)
        return
    lang = util.lang_of(fname)
    if not lang:
        await update.message.reply_text("أرسل ملف بايثون (.py) أو PHP (.php) فقط.")
        return
    if db.pro_active(u) and u.get("pro_lang") and lang != u["pro_lang"]:
        await update.message.reply_text(
            "اشتراكك Pro للـ %s فقط. للغة التانية تواصل مع المطور."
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
            "رصيدك غير كافٍ: الرفع يكلّف %d نقطة ومعك %d.\n"
            "جمّع نقاط من الهدية اليومية أو من رابط الدعوة الخاص بك."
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
                "الملف مرفوض: يحتوي على كود ضار (%s)، ولم يُحفظ ولم يُشغَّل.\n"
                "الحساب اتوقف." % reason)
        else:
            await msg.edit_text(
                "الملف لم يُرفع: يحتوي على استدعاء غير مسموح (%s).\n"
                "أزله من الكود وارفع مرة أخرى، وحسابك يعمل بشكل طبيعي." % reason)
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
            "هذا الملف عندك بالفعل: <b>%s</b>\n"
            "اللغة: %s\nاتضاف: %s\nالحجم: من %s لـ %s\nالحالة الآن: %s\n\n"
            "إذا استبدلته، النسخة الجديدة تحل مكان القديمة في نفس المكان، "
            "وبتفضل نفس الإعدادات: التوكن وتاريخ الإضافة."
            % (_h.escape(old["name"], quote=False),
               "PHP" if lang == "php" else "بايثون", added_txt,
               util.fmt_size(old.get("size") or 0),
               util.fmt_size(doc.file_size or 0),
               "يعمل" if running else "متوقف"),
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
        meta["token"] = extract_token(path) or old.get("token")
        meta["added"] = old.get("added", meta["added"])
        if runner.is_running(uid, fname):
            await runner.stop(uid, fname)
            note = "\nالنسخة القديمة كانت تعمل واتوقفت. شغّل الملف مرة أخرى بكلمة files."
        u["files"][names.index(fname)] = meta
    else:
        u["files"].append(meta)
    cost_note = ""
    if db.is_owner(uid):
        cost_note = "\nأنت المالك: لا يوجد خصم نقاط ورفع بلا حدود."
    elif db.pro_active(u):
        cost_note = "\nاشتراك البوتات Pro: لا يوجد خصم نقاط."
    else:
        u["points"] = u.get("points", 0) - UPLOAD_COST
        cost_note = "\nاتخصم %d نقطة، رصيدك الآن: %d" % (UPLOAD_COST, u["points"])
    db.mark()
    print("[scan] accept uid=%s file=%s lang=%s size=%s"
          % (uid, fname, lang, doc.file_size or 0), flush=True)
    await msg.edit_text(
        "الفحص سليم والملف اتحفظ: %s%s%s\n"
        "روح على «ملفاتي» واختار الملف وشغّله بنفسك. "
        "لن يعمل تلقائيًا." % (fname, note, cost_note))
    await send_files_list(update.message, db, runner, uid, u)


GH_RE = re.compile(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)"
                    r"(?:/(?:blob|tree)/([\w.\-/]+))?", re.I)
GH_MAX_BYTES = 4 * 1024 * 1024
GH_MAX_FILES = 400


def _gh_reason(err):
    """A plain explanation for a failed GitHub fetch."""
    msg = str(err or "")
    if "http 404" in msg:
        return ("الملف أو الريبو غير موجود، أو الريبو خاص. "
                "لازم يكون عام، أو ابعت رابط الملف نفسه.")
    if "http 403" in msg or "http 429" in msg:
        return "GitHub رفض الطلب مؤقتًا (حد الطلبات). جرّب بعد دقيقة."
    if "too big" in msg:
        return "الحجم أكبر من %s." % util.fmt_size(GH_MAX_BYTES)
    if "http 5" in msg:
        return "مشكلة مؤقتة عند GitHub. جرّب بعد قليل."
    return "خطأ شبكة أو رابط غير صالح (%s)." % msg[:90]


def _gh_parts(url):
    m = GH_RE.search(url or "")
    if not m:
        return None
    owner, repo, rest = m.group(1), m.group(2), m.group(3) or ""
    repo = repo[:-4] if repo.endswith(".git") else repo
    return owner, repo, rest


async def _gh_fetch_file(owner, repo, path, ref=None):
    url = "https://raw.githubusercontent.com/%s/%s/%s/%s" % (
        owner, repo, ref or "HEAD", path)
    return await util.fetch_url(url, GH_MAX_BYTES)


async def _gh_import(update, ctx, db, uid, u, url):
    """Download a bot from GitHub, scan it, and host the main file."""
    import tarfile
    parts = _gh_parts(url)
    if not parts:
        return False
    owner, repo, rest = parts
    runner = _runner(ctx)
    msg = await update.message.reply_text("بجلب الملف من GitHub...")
    max_files, max_size = db.limits_for(uid, u)
    try:
        if "/blob/" in (url or ""):
            tail = url.split("/blob/", 1)[1].split("?")[0].split("#")[0]
            bits = tail.split("/", 1)
            if len(bits) != 2:
                await msg.edit_text("رابط الملف غير مفهوم. أرسل رابط ملف داخل "
                                    "الريبو أو رابط الريبو نفسه.")
                return True
            ref, path = bits[0], bits[1]
            data = None
            err = None
            for _try in range(2):
                try:
                    data = await _gh_fetch_file(owner, repo, path, ref)
                    break
                except Exception as e:
                    err = e
            if data is None:
                await msg.edit_text("جلب الملف من GitHub فشل: %s"
                                    % _gh_reason(err))
                return True
            base = os.path.basename(path)
            return await _gh_store(update, ctx, db, uid, u, msg, base, data,
                                   url, max_files)
        # a repository: take the default branch tarball
        last = None
        for ref in ("main", "master"):
            try:
                blob = await util.fetch_url(
                    "https://codeload.github.com/%s/%s/tar.gz/%s"
                    % (owner, repo, ref), GH_MAX_BYTES, 40)
                last = None
                break
            except Exception as e:
                last = e
                blob = None
        if blob is None:
            await msg.edit_text("تنزيل الريبو من GitHub فشل: %s"
                                % _gh_reason(last))
            return True
    except Exception as e:
        await msg.edit_text("جلب الملف من GitHub فشل: %s" % _gh_reason(e))
        return True

    try:
        tf = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz")
        members = [m for m in tf.getmembers()
                   if m.isfile()
                   and m.name.lower().endswith(scanner.SCAN_EXT)]
        if len(members) > GH_MAX_FILES:
            await msg.edit_text(
                "الريبو فيه %d ملفًا نصيًا، والحد %d. "
                "أرسل رابط ملف واحد بدل الريبو كله."
                % (len(members), GH_MAX_FILES))
            return True
        cands = []
        scanned = 0
        for m in members:
            if m.size > 2 * 1024 * 1024:
                continue
            try:
                fh = tf.extractfile(m)
                data = fh.read() if fh else b""
            except Exception:
                continue
            if not data:
                continue
            scanned += 1
            if m.name.lower().endswith((".py", ".php")):
                cands.append((m.size, m.name, data))
        if not cands:
            await msg.edit_text(
                "لا يوجد ملف بايثون أو PHP في الريبو (فحصت %d ملفًا نصيًا)."
                % scanned)
            return True
        def _rank(c):
            size, name, data = c
            base = os.path.basename(name).lower()
            nice = base in ("bot.py", "main.py", "app.py", "bot.php",
                            "index.php", "run.py")
            low = data[:20000].lower()
            looks_bot = any(k in low for k in (b"telegram", b"telebot",
                                               b"commandhandler", b"aiogram",
                                               b"bot(", b"webhook"))
            return (0 if nice else 1, 0 if looks_bot else 1,
                    name.count("/"), -size)
        cands.sort(key=_rank)
        main_name, main_data, why = None, None, ""
        for size, name, data in cands[:12]:
            verdict, reason = scanner.scan_bytes(data, name)
            if not verdict:
                main_name, main_data = name, data
                break
            why = why or "%s: %s" % (name, reason)
        if main_name is None:
            await msg.edit_text(
                "فحصت أكبر الملفات في الريبو ولم يصلح أيها للاستضافة (%s)."
                % why[:200])
            return True
        return await _gh_store(update, ctx, db, uid, u, msg,
                               os.path.basename(main_name), main_data,
                               url, max_files)
    except tarfile.TarError as e:
        await msg.edit_text("الريبو ليس أرشيفًا صالحًا: %r" % e)
        return True


async def _gh_store(update, ctx, db, uid, u, msg, base, data, url, max_files):
    runner = _runner(ctx)
    lang = util.lang_of(base)
    if not lang:
        await msg.edit_text("الملف من GitHub ليس بايثون ولا PHP.")
        return True
    if len(data) > db.limits_for(uid, u)[1]:
        await msg.edit_text("الملف أكبر من المسموح.")
        return True
    have = [f["name"] for f in u["files"]]
    if base not in have and len(u["files"]) >= max_files:
        await msg.edit_text("وصلت للحد الأقصى (%d ملف)." % max_files)
        return True
    free_upload = db.is_owner(uid) or db.pro_active(u)
    if not free_upload and u.get("points", 0) < UPLOAD_COST:
        await msg.edit_text("رصيدك غير كافٍ: الرفع يكلّف %d نقطة." % UPLOAD_COST)
        return True
    path = os.path.join(util.user_dir(uid), base)
    with open(path, "wb") as fh:
        fh.write(data)
    os.chmod(path, 0o644)
    ok, out = await _syntax_check(path, lang)
    if not ok:
        try:
            os.remove(path)
        except OSError:
            pass
        await msg.edit_text("خطأ في الملف %s:\n<code>%s</code>"
                            % (base, out[-1200:]), parse_mode="HTML")
        return True
    meta = {"name": base, "file_id": None, "gh_url": url, "lang": lang,
            "size": len(data), "added": int(time.time()), "running": False,
            "token": None, "review": "approved", "paid_points": 0}
    if base in have:
        old = u["files"][have.index(base)]
        meta["token"] = extract_token(path) or old.get("token")
        meta["added"] = old.get("added", meta["added"])
        u["files"][have.index(base)] = meta
    else:
        u["files"].append(meta)
    if not (db.is_owner(uid) or db.pro_active(u)):
        u["points"] = u.get("points", 0) - UPLOAD_COST
    db.mark()
    print("[gh] accept uid=%s file=%s lang=%s url=%s"
          % (uid, base, lang, url), flush=True)
    await msg.edit_text(
        "تم الجلب والفحص والحفظ: %s (%s).\nشغّله بنفسك من «ملفاتي»."
        % (base, util.fmt_size(len(data))), parse_mode="HTML")
    await send_files_list(update.message, db, runner, uid, u)
    return True


async def _bot_zip_upload(update, ctx, db, uid, u, doc, fname):
    """A ZIP from the user: unpack, scan every member, host the bot inside."""
    import zipfile
    runner = _runner(ctx)
    msg = await update.message.reply_text("بفحص محتويات ملف ZIP...")
    dest = os.path.join(util.user_dir(uid), "." + fname + ".zip")
    try:
        tmp = await util.download_file(ctx.bot, uid, doc.file_id, fname, dest=dest)
    except Exception as e:
        await msg.edit_text("تحميل الملف فشل: %r" % e)
        return
    max_files, max_size = db.limits_for(uid, u)
    try:
        with zipfile.ZipFile(tmp) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            if not infos:
                await msg.edit_text("ملف ZIP فارغ.")
                return
            if len(infos) > 200:
                await msg.edit_text(
                    "ملف ZIP فيه %d ملفًا، والحد 200." % len(infos))
                return
            names = [i.filename for i in infos]
            root = [n for n in names
                    if "/" not in n.strip("/")
                    and n.lower().endswith(("index.html", "index.php"))]
            if root:
                await msg.edit_text("هذا ZIP لموقع، سأرفعه كموقع.")
                await _site_upload(update, ctx, db, uid, u, doc)
                return
            total = sum(i.file_size for i in infos)
            if total > max_size:
                await msg.edit_text(
                    "محتوى ZIP أكبر من المسموح (%s)." % util.fmt_size(max_size))
                return
            listing, main_name, main_size = [], None, 0
            for i in infos:
                data = b""
                if i.file_size <= 2 * 1024 * 1024:
                    try:
                        data = z.read(i)
                    except (RuntimeError, zipfile.BadZipFile):
                        data = b""
                elif i.filename.lower().endswith((".py", ".php")):
                    # Too big to scan means too big to run unread.
                    await msg.edit_text(
                        "الملف %s أكبر من 2 ميجا، فلا يمكن فحصه. "
                        "قسّمه أو صغّره ثم ارفعه." % i.filename)
                    return
                verdict, reason = (scanner.scan_bytes(data, i.filename)
                                   if data else ("", ""))
                if verdict:
                    await ban_and_report(ctx.bot, db, runner, uid, u, tmp,
                                         i.filename, reason,
                                         ban=(verdict == "ban"))
                    await msg.edit_text(
                        "ملف ZIP مرفوض: الملف %s يحتوي على %s. لم يُحفظ شيء."
                        % (i.filename, reason))
                    return
                listing.append("• %s (%s)" % (i.filename,
                                              util.fmt_size(i.file_size)))
                if (data
                        and i.filename.lower().endswith((".py", ".php"))
                        and i.file_size > main_size):
                    main_name, main_size = i.filename, i.file_size
            if not main_name:
                await msg.edit_text(
                    "لا يوجد ملف بايثون (.py) أو PHP (.php) داخل ZIP.\n"
                    "المحتوى: " + ("\n".join(listing[:20]) or "—"))
                return
            code = z.read(main_name)
    except zipfile.BadZipFile:
        await msg.edit_text("الملف ليس ZIP صالحًا.")
        return
    except Exception as e:
        await msg.edit_text("فك ZIP فشل: %r" % e)
        return

    base = os.path.basename(main_name)
    lang = util.lang_of(base)
    if not lang:
        await msg.edit_text("ملف البوت داخل ZIP ليس بايثون ولا PHP.")
        return
    if db.pro_active(u) and u.get("pro_lang") and lang != u["pro_lang"]:
        await msg.edit_text(
            "اشتراكك Pro للـ %s فقط. للغة الأخرى تواصل مع المطور."
            % config.LANG_LABEL.get(u["pro_lang"], ""))
        return
    have = [f["name"] for f in u["files"]]
    if base not in have and len(u["files"]) >= max_files:
        await msg.edit_text("وصلت للحد الأقصى (%d ملف)." % max_files)
        return
    free_upload = db.is_owner(uid) or db.pro_active(u)
    if not free_upload and u.get("points", 0) < UPLOAD_COST:
        await msg.edit_text(
            "رصيدك غير كافٍ: الرفع يكلّف %d نقطة ومعك %d."
            % (UPLOAD_COST, u.get("points", 0)))
        return
    path = os.path.join(util.user_dir(uid), base)
    with open(path, "wb") as fh:
        fh.write(code)
    os.chmod(path, 0o644)
    ok, out = await _syntax_check(path, lang)
    if not ok:
        try:
            os.remove(path)
        except OSError:
            pass
        await msg.edit_text("خطأ في الملف %s:\n<code>%s</code>"
                            % (base, out[-1500:]), parse_mode="HTML")
        return
    meta = {"name": base, "file_id": doc.file_id, "zip_member": main_name,
            "lang": lang, "size": main_size, "added": int(time.time()),
            "running": False, "token": None, "review": "approved",
            "paid_points": 0}
    note = ""
    if base in have:
        old = u["files"][have.index(base)]
        meta["token"] = extract_token(path) or old.get("token")
        meta["added"] = old.get("added", meta["added"])
        if runner.is_running(uid, base):
            await runner.stop(uid, base)
            note = "\nالنسخة القديمة كانت تعمل وأُوقفت. شغّل الملف مرة أخرى."
        u["files"][have.index(base)] = meta
    else:
        u["files"].append(meta)
    if db.is_owner(uid) or db.pro_active(u):
        cost_note = "\nلا يوجد خصم نقاط."
    else:
        u["points"] = u.get("points", 0) - UPLOAD_COST
        cost_note = "\nخُصم %d نقطة، رصيدك الآن: %d" % (UPLOAD_COST,
                                                         u["points"])
    db.mark()
    print("[scan] zip accept uid=%s file=%s member=%s lang=%s"
          % (uid, base, main_name, lang), flush=True)
    await msg.edit_text(
        "فُك ملف ZIP وفحصت %d ملفًا، والملف المستضاف: %s (%s)%s%s\n"
        "شغّله بنفسك من «ملفاتي». لن يعمل تلقائيًا."
        % (len(infos), base, util.fmt_size(main_size), note, cost_note),
        parse_mode="HTML")
    await send_files_list(update.message, db, runner, uid, u)


async def _syntax_check(path, lang):
    import shutil as _sh
    import tempfile as _tf
    tmpdir = _tf.mkdtemp(prefix="uhpc-")
    if lang == "python":
        cfile = os.path.join(tmpdir, "out.pyc")
        cmd = ["python3", "-c",
               "import py_compile,sys;py_compile.compile(sys.argv[1],cfile=sys.argv[2],doraise=True)",
               path, cfile]
    else:
        cmd = ["php", "-l", path]
    try:
        p = await asyncio.create_subprocess_exec(
            *cmd, cwd=tmpdir,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmpdir,
                 "TMPDIR": tmpdir},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=20)
        return p.returncode == 0, out.decode("utf-8", "replace")
    except Exception as e:
        return False, str(e)
    finally:
        _sh.rmtree(tmpdir, ignore_errors=True)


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
        cost = "أنت المالك: رفع المواقع بلا حدود ولا يوجد خصم نقاط."
    elif db.site_active(u):
        cost = "اشتراك استضافة المواقع: لا يوجد خصم نقاط."
    else:
        cost = "رفع الموقع يكلّف %d نقطة، ورصيدك %d." % (SITE_COST, u.get("points", 0))
    cap = ("من %d" % max_sites) if max_sites else "بلا حد"
    if blocks:
        txt = ("مواقعك (%d %s):\n\n%s\n\n%s"
               % (len(own), cap, "\n\n".join(blocks), cost))
    else:
        txt = ("لا توجد مواقع بعد. اضغط رفع موقع جديد.\n\n"
               "ارفع ملف zip يحتوي على index.html، أو ملف HTML واحد.\n"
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
            "أرسل الموقع كملف zip أو ملف HTML واحد.")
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
            "رصيدك غير كافٍ: رفع الموقع يكلّف %d نقطة ومعك %d.\n"
            "جمّع نقاط من الهدية اليومية أو من رابط الدعوة الخاص بك."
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
                "الموقع مرفوض: يحتوي على كود ضار (%s)، ولم يُحفظ ولم يُشغَّل.\n"
                "الحساب اتوقف." % reason)
        else:
            await status.edit_text(
                "الموقع لم يُرفع: يحتوي على استدعاء غير مسموح (%s).\n"
                "عدّله وارفع مرة أخرى، وحسابك يعمل بشكل طبيعي." % reason)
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
        await status.edit_text("الملف غير صالح كموقع: %s" % str(e)[:120])
        return
    if not sites.has_index(uid, site):
        sites.remove_site(u, uid, site["id"])
        await status.edit_text(
            "الملف مرفوع فقط لا يحتوي على index.html ولا index.php، فلن يفتح الموقع.\n"
            "أضف index.html في أول المجلد وارفع مرة أخرى. لم تُخصم منك نقاط.")
        return
    if site["kind"] == "static":
        if not cf.enabled():
            sites.remove_site(u, uid, site["id"])
            await status.edit_text(
                "استضافة المواقع غير متاحة الآن، ولم تُخصم منك نقاط.\n"
                "حاول مرة أخرى بعد قليلًا.")
            return
        try:
            count = await cf.count_projects()
        except Exception:
            count = -1
        if count >= config.SITE_ACCOUNT_GUARD:
            sites.remove_site(u, uid, site["id"])
            await status.edit_text(
                "الاستضافة وصلت للحد الأقصى من المواقع الآن.\n"
                "الملف لم يُخزَّن وماتخصمش منك شيء، وبلغنا صاحب البوت.")
            for _oid in config.OWNER_IDS:
                try:
                    await ctx.bot.send_message(
                        _oid, "تنبيه: وصلت مواقع Cloudflare إلى %d مشروع، "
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
                "الموقع لم يُرفع على الشبكة: %s\nلم تُخصم منك نقاط، حاول مرة أخرى."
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
        cost_note = "\nأنت المالك: لا يوجد خصم نقاط ورفع بلا حدود."
    elif db.site_active(u):
        cost_note = "\nاشتراك استضافة المواقع: لا يوجد خصم نقاط."
    else:
        u["points"] = u.get("points", 0) - SITE_COST
        cost_note = "\nاتخصم %d نقطة، رصيدك الآن: %d" % (SITE_COST, u["points"])
    db.mark()
    link = sites.public_url(uid, site)
    share = "https://t.me/share/url?url=%s&text=%s" % (
        quote(link, safe=""), quote("اعرض الموقع التي عملته", safe=""))
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("فتح الموقع", url=link)],
                               [InlineKeyboardButton("مشاركة الرابط", url=share)]])
    await status.edit_text(
        "الموقع اترفع واشتغل.\nالنوع: %s\nالرابط:\n%s%s"
        % ("PHP" if site["kind"] == "php" else "HTML", link, cost_note),
        reply_markup=kb)


async def send_files_list(msg, db, runner, uid, u):
    if not u["files"]:
        await msg.reply_text("لا توجد ملفات بعد. ارفع ملف بكلمة upload.")
        return
    max_files, _ = db.limits_for(uid, u)
    await msg.reply_text(
        "ملفاتك (%d/%s) - اضغط على أي ملف للتحكم به:"
        % (len(u["files"]), "∞" if db.pro_active(u) or db.is_owner(uid) else str(max_files)),
        reply_markup=util.files_kb(u, runner, uid))


async def _token_input(update, ctx, db, runner, uid, u, idx, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("هذا الملف غير موجود الآن.")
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
            "هذا التوكن غير صحيح. أرسل توكن البوت كما أعطاه لك BotFather"
            "(أرقام:حروف)، أو أرسل كلمة الغاء للإلغاء.")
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
        reply += "واتغيّر داخل الملف نفسه."
    else:
        reply += "سيُرسَل للبوت الخاص بك كمتغير بيئة BOT_TOKEN وقت التشغيل."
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
        await update.message.reply_text("الملف غير موجود.")
        return
    raw = (text or "").strip().translate(_AR_TO_ASCII)
    raw = raw.replace(",", "").replace("\u066c", "").replace(" ", "")
    if not raw.isdigit():
        await update.message.reply_text(
            "يجب إرسال رقم صحيح. مثال: 115\n"
            "وإذا تريد ترجع للعدّ التلقائي، افتح لوحة الملف واضغط "
            "«رجوع للعدّ التلقائي».")
        return
    n = int(raw)
    if n > 100000000:
        await update.message.reply_text("الرقم كبير جدًا. أرسل رقم أصغر.")
        return
    meta["users_manual"] = n
    db.mark()
    await update.message.reply_text(
        "تمام، %s سيعرض «%s»."
        % (meta["name"], util.users_primary(uid, meta["name"], meta)[0]),
        reply_markup=util.section_kb())


_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")


async def _env_input(update, ctx, db, runner, uid, u, idx, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("الملف غير موجود.")
        return
    raw = text.strip()
    if "=" not in raw:
        await update.message.reply_text(
            "الصيغة لازم تكون NAME=VALUE. مثال: API_KEY=abc123\n"
            "حاول مرة أخرى.")
        return
    key, _, val = raw.partition("=")
    key, val = key.strip(), val.strip()
    if not _ENV_KEY.match(key):
        await update.message.reply_text(
            "اسم المتغير لازم يبدأ بحرف أو _ ويكون حروف إنجليزي وأرقام و _ فقط.\n"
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
            InlineKeyboardButton("إعادة تشغيل لكي يقرأها",
                                 callback_data="f:restart:%d" % idx)]])
    await update.message.reply_text(
        "اتحفظ المتغير %s في %s.\n%s"
        % (key, meta["name"],
           "البوت يعمل الآن، فلازم تعيد تشغيله لكي يقرا المتغير الجديد."
           if running else "هيتقرأ أول ما تشغّل البوت."),
        reply_markup=kb)


_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


async def _sched_input(update, ctx, db, runner, uid, u, idx, which, text):
    try:
        meta = u["files"][idx]
    except IndexError:
        await update.message.reply_text("الملف غير موجود.")
        return
    t = text.strip().replace("\u0660", "0")
    m = _TIME_RE.match(t)
    if not m:
        await update.message.reply_text(
            "الوقت لازم يكون بالشكل HH:MM مثل 07:30 أو 23:00. حاول مرة أخرى.")
        return
    hhmm = "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
    sc = meta.setdefault("sched", {})
    sc[which] = hhmm
    db.mark()
    label = "التشغيل" if which == "on" else "الإيقاف"
    await update.message.reply_text(
        "تمام، وقت %s لـ %s أصبح %s بتوقيت مصر.\n"
        "التشغيل: %s\nالإيقاف: %s"
        % (label, meta["name"], hhmm,
           sc.get("on") or "غير محدد", sc.get("off") or "غير محدد"),
        reply_markup=util.section_kb())


def _ai_split(text, size=3800):
    """Split a long answer into Telegram-sized messages on line breaks."""
    out, cur = [], ""
    for line in (text or "").splitlines(True):
        if len(cur) + len(line) > size:
            if cur:
                out.append(cur)
            cur = line[:size]
        else:
            cur += line
    if cur:
        out.append(cur)
    return out or [""]


LONG_ASK = (
    "اكتب العناصر من رقم %d إلى %d فقط، بلا أي مقدمة أو خاتمة. "
    "كل عنصر في سطر مستقل بالشكل: النص | المصدر. "
    "ممنوع تمامًا أن تكتب تعليقًا أو نقاطًا أو عبارة مثل «هنا يتم إكمال» أو "
    "«...» مكان أي عنصر: إما أن تكتب العنصر كاملًا أو تحذف السطر.")


def _big_request(text):
    """How many items a request asks for, when it asks for a big list."""
    m = re.search(r"(\d{2,4})", text or "")
    if not m:
        return 0
    n = int(m.group(1))
    return n if 50 <= n <= 1000 else 0


async def _ai_build_items(db, n, topic):
    """Build a long list in rounds, so one huge reply is not required."""
    items, chunk, start = [], 50, 1
    rounds = min(20, (n + chunk - 1) // chunk)
    for _ in range(rounds):
        end = min(n, start + chunk - 1)
        prompt = (LONG_ASK % (start, end)) + "\nالموضوع: " + topic[:400]
        got = []
        for attempt in range(2):
            try:
                out = await ai.ask([{"role": "user", "content": prompt}],
                                   agent="summary", max_tokens=1600, db=db)
            except Exception as e:
                print("[ai] long round failed: %r" % e, flush=True)
                break
            if ai.looks_placeholder(out) or ai.looks_refusal(out):
                print("[ai] round %d-%d had a gap, retrying" % (start, end),
                      flush=True)
                continue
            for line in (out or "").splitlines():
                line = line.strip().lstrip("-•*0123456789. ")
                if "|" in line and len(line) > 12:
                    got.append(line)
            if got:
                break
        items.extend(got)
        start = end + 1
        if start > n:
            break
    # top up if the model came short
    extra = 0
    while len(items) < n and extra < 4:
        extra += 1
        need = n - len(items)
        a, b = 1, min(50, need)
        prompt = ((LONG_ASK % (a, b)) + "\nالموضوع: " + topic[:400]
                  + "\nهذه دفعة إضافية مطلوبة، اكتب عناصر جديدة غير مكررة.")
        try:
            out = await ai.ask([{"role": "user", "content": prompt}],
                               agent="summary", max_tokens=1600, db=db)
        except Exception:
            break
        if ai.looks_placeholder(out) or ai.looks_refusal(out):
            continue
        for line in (out or "").splitlines():
            line = line.strip().lstrip("-•*0123456789. ")
            if "|" in line and len(line) > 12 and line not in items:
                items.append(line)
    return items[:n]


def _php_from_items(items, title):
    rows = []
    for it in items:
        text_part, _, src = it.partition("|")
        rows.append("  [%s, %s]," % (_php_str(text_part.strip()),
                                     _php_str(src.strip() or "—")))
    body = "\n".join(rows)
    return ("<?php\n// %s\n$items = [\n%s\n];\n"
            "header('Content-Type: application/json; charset=utf-8');\n"
            "$i = isset($_GET['i']) ? (int)$_GET['i'] : array_rand($items);\n"
            "echo json_encode(['count' => count($items), "
            "'item' => $items[$i] ?? null], JSON_UNESCAPED_UNICODE);\n"
            "?>\n" % (title, body))


def _php_str(v):
    return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"


async def _send_built_zip(update, fname, code, note):
    import io as _io
    import zipfile
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(fname, code)
        z.writestr("README.txt", note)
    buf.seek(0)
    await update.message.reply_document(
        document=buf, filename="ultrahost-file.zip",
        caption="الملف كامل في ZIP، جاهز للرفع.")


async def _send_bot_zip(update, u, code):
    """Package code the AI wrote into a zip the user can keep and upload."""
    import io as _io
    import zipfile
    name = "bot.py"
    if "<?php" in code[:400].lower():
        name = "bot.php"
    readme = ("حزمة بوت جاهزة من UltraHost\n\n"
              "1) الملف %s هو البوت نفسه.\n"
              "2) ارفعه على البوت بكلمة upload، وسيُفحص أمنيًا قبل الحفظ.\n"
              "3) بعد الحفظ شغّله بنفسك من «ملفاتي»." % name)
    reqs = ("python-telegram-bot>=21,<22\n" if name.endswith(".py") else "")
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, code)
        z.writestr("README.txt", readme)
        if reqs:
            z.writestr("requirements.txt", reqs)
    buf.seek(0)
    fname = "ultrahost-bot.zip"
    try:
        await update.message.reply_document(
            document=buf, filename=fname,
            caption="هذه حزمة البوت كاملة في ملف ZIP. ارفعها كما هي.")
    except Exception as e:
        print("[ai] zip send failed: %r" % e, flush=True)
        await update.message.reply_text(
            "كتبت البوت لكن إرسال ملف ZIP فشل. أعد الطلب مرة أخرى.")


async def _ai_chat(update, ctx, db, uid, u, text):
    if not ai.enabled():
        await update.message.reply_text(
            "الذكاء الاصطناعي غير متاح الآن. حاول مرة أخرى بعد قليلًا.")
        return
    ok, used, limit = ai.quota(db, uid, u)
    if not ok:
        await update.message.reply_text(
            "خلصت رسايل الذكاء اليوم (%d رسالة).\n"
            "ارجع غدًا، أو ابدأ محادثة جديدة لما تحب." % limit)
        return
    hist = ai.history(u)
    agent = ai.pick_agent(text)
    big = _big_request(text)
    low_txt = (text or "").lower()
    if big and (agent == "bot" or "بوت" in low_txt or "php" in low_txt
                or "بايثون" in low_txt or "ملف" in low_txt):
        await update.message.reply_text(
            "سأجهّز %d عنصرًا في ملف واحد. قد يستغرق ذلك دقيقة أو دقيقتين." % big)
        items = await _ai_build_items(db, big, text)
        if not items:
            await update.message.reply_text(
                "لم أستطع تجهيز العناصر الآن. حاول مرة أخرى بعد قليل.")
            return
        if "php" in (text or "").lower():
            code = _php_from_items(items, "UltraHost")
            fname = "hadiths.php"
        else:
            code = ("ITEMS = [\n"
                    + "\n".join("    %r," % it for it in items) + "\n]\n")
            fname = "items.py"
        ai.consume(db, uid, u)
        db.mark()
        note = ("عدد العناصر: %d\n"
                "الملف %s جاهز للرفع بكلمة upload، وسيُفحص أمنيًا قبل الحفظ."
                % (len(items), fname))
        try:
            await _send_built_zip(update, fname, code, note)
        except Exception as e:
            print("[ai] built zip send failed: %r" % e, flush=True)
            await update.message.reply_text(
                "جهّزت الملف لكن إرساله فشل. حاول مرة أخرى.")
            return
        await update.message.reply_text(
            "الملف وصل، وفيه %d عنصرًا فعليًا (طلبت %d)." % (len(items), big))
        return
    hist.append({"role": "user", "content": (text or "")[:4000]})
    note = await update.message.reply_text("بفكر...")
    try:
        out = await ai.ask(hist[-20:], agent=agent, db=db)
        if ai.looks_refusal(out):
            print("[ai] refusal reply, retrying once", flush=True)
            hist.append({"role": "user",
                         "content": "أعد الطلب: لا تقل إنك لا تستطيع إرسال "
                                    "ملفات. أعد الكود كاملًا في ردك فقط."})
            out = await ai.ask(hist[-20:], agent=agent, db=db)
            hist.pop()
    except Exception as e:
        print("[ai] chat failed: %r" % e, flush=True)
        try:
            hist.pop()
        except IndexError:
            pass
        await note.edit_text("الذكاء غير متاح الآن، حاول مرة أخرى بعد قليلًا.")
        return
    ai.consume(db, uid, u)
    hist.append({"role": "assistant", "content": out[:4000]})
    del hist[:-20]
    db.mark()
    try:
        await note.delete()
    except Exception:
        pass
    for part in _ai_split(out):
        await update.message.reply_text(part)
    if agent == "bot":
        code = ai.code_block(out)
        if code and len(code) > 80:
            await _send_bot_zip(update, u, code)
    await update.message.reply_text(
        "متبقٍ لك %d رسالة اليوم." % max(0, limit - used - 1),
        reply_markup=util.ai_kb())


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user is None:
        return
    db, runner = _db(ctx), _runner(ctx)
    uid = update.effective_user.id
    u = db.user(uid)
    if not u:
        await update.message.reply_text("أرسل /start الأول لكي نفتح حسابك.")
        return
    if u.get("blocked"):
        return
    if (db.state["settings"].get("maintenance")
            and not db.is_admin(uid)):
        await update.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت قيد التحديث الآن، حاول مرة أخرى بعد قليلًا.")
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
            "الرابط سيكون <الاسم>.pages.dev، مثال: ahmed-news"
            % (config.SITE_SLUG_MIN, config.SITE_SLUG_MAX),
            reply_markup=util.section_kb())
        return
    if ua and ua[0] == "siteslug":
        await _slug_input(update, ctx, db, uid, u, text)
        return

    if word == util.BTN_AI:
        ctx.user_data["ai_mode"] = True
        ok, used, limit = ai.quota(db, uid, u)
        await update.message.reply_text(
            "اسأل الذكاء الاصطناعي عن أي شيء تخص بوتك أو كودك.\n"
            "معك %d رسالة اليوم، ومتبقٍ %d.\n"
            "«محادثة جديدة» بتبدأ من الأول." % (limit, max(0, limit - used)),
            reply_markup=util.ai_kb())
        return
    if ctx.user_data.get("ai_mode") and word == util.BTN_NEWCHAT:
        ai.reset_history(u)
        db.mark()
        await update.message.reply_text("ابتدينا محادثة جديدة.",
                                        reply_markup=util.ai_kb())
        return
    if ctx.user_data.get("ai_mode") and word in (util.BTN_BACK, util.BTN_MENU):
        ctx.user_data["ai_mode"] = False
        await update.message.reply_text(
            util.menu_hint(db.is_admin(uid)),
            reply_markup=util.main_menu(db.is_admin(uid)))
        return
    if ctx.user_data.get("ai_mode") and text and not text.startswith("/"):
        # A menu button always does its own job; only free text goes to the AI.
        if (word in util.MENU_WORDS
                or word in (util.BTN_AI, util.BTN_CANCEL, util.BTN_PANEL)):
            ctx.user_data["ai_mode"] = False
        else:
            await _ai_chat(update, ctx, db, uid, u, text)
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
            "نصائح مهمة لكي يبقى البوت الخاص بك يعمل:\n"
            "1) إذا كنت تستخدم مكتبة طلبات خام مثل urllib، اجعل مهلة الـ long-poll "
            "قصيرة (10 ثواني) - المهالات الطويلة ممكن تنقطع على السيرفر.\n"
            "2) سجّل توكن البوت الخاص بك من زر تغيير التوكن لكي يتفضل محفوظ.\n"
            "3) راقب السجلات من زر السجلات أول بأول - أي خطأ هيظهر هناك.\n"
            "4) البوت يُعاد تشغيله تلقائيًا إذا توقف - سيصلك إشعار بذلك.\n"
            "5) حمّل نسخة من ملفك كل قليلًا من زر تحميل نسخة.",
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
            "تريد ترفع إيه؟\n\n"
            "بوت: ملف بايثون (.py) أو PHP (.php) هيتفحص وبعدها تشغّله من كلمة files (5 نقاط).\n"
            "موقع: ملف zip يحتوي على index.html أو ملف HTML واحد، وهيديك رابط جاهز (10 نقاط).",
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
        _ok, ai_used, ai_limit = ai.quota(db, uid, u)
        await update.message.reply_text(
            "الاسم: %s\nالرقم (ID): <code>%d</code>\n"
            "اشتراك البوتات: %s\nاشتراك المواقع: %s\n"
            "النقاط: %d\n"
            "الملفات: %d / %s (تعمل الآن: %d)\n"
            "المواقع: %d\n"
            "رسائل الذكاء الاصطناعي اليوم: %d من %d\n"
            "دعوت: %d\nرابط دعوتك: https://t.me/%s?start=%d"
            % (u["name"], uid, util.fmt_plan(db, u), util.fmt_site_plan(db, u),
               u.get("points", 0),
               len(u["files"]),
               ("∞" if db.pro_active(u) or db.is_owner(uid) else str(max_files)), running,
               len(u.get("sites", [])),
               ai_used, ai_limit,
               u.get("refs", 0), me.username, uid),
            parse_mode="HTML", reply_markup=util.section_kb())
    elif word == util.BTN_INVITE:
        me = await ctx.bot.get_me()
        link = "https://t.me/%s?start=%d" % (me.username, uid)
        share = "https://t.me/share/url?url=%s&text=%s" % (
            quote(link, safe=""),
            quote("بوت استضافة بوتات تليجرام: ارفع بوتك وشغّله دون سيرفر", safe=""))
        rows = []
        try:
            rows.append([InlineKeyboardButton(
                "نسخ الرابط", copy_text=CopyTextButton(text=link))])
        except (TypeError, NameError):
            pass
        rows.append([InlineKeyboardButton("مشاركة الرابط", url=share)])
        await update.message.reply_text(
            "رابط دعوتك الخاص:\n%s\n\nكل دعوة ناجحة = %d نقطة هدية.\n"
            "دعوت لحد الآن: %d" % (link, INVITE_REWARD, u.get("refs", 0)),
            reply_markup=InlineKeyboardMarkup(rows))
    elif word == util.BTN_GIFT:
        await _gift(update, db, u)
    elif word == util.BTN_PRO:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Pro للبوتات — بايثون",
                                  callback_data="pro:lang:python"),
             InlineKeyboardButton("Pro للبوتات — PHP",
                                  callback_data="pro:lang:php")],
            [InlineKeyboardButton("Pro لاستضافة المواقع",
                                  callback_data="pro:site")],
            [InlineKeyboardButton("تواصل مع المطور",
                                  url="https://t.me/AhmedWaelOmran01")]])
        await update.message.reply_text("الاشتراكات",
                                        reply_markup=util.section_kb())
        await update.message.reply_text(PRO_PAGE, reply_markup=kb)
    elif _gh_parts(text):
        await _gh_import(update, ctx, db, uid, u, text)
    elif not db.is_admin(uid):
        await update.message.reply_text(
            "لم أفهم الطلب.\nأرسل كلمة من هذه الكلمات:\n"
            + util.menu_hint(False)
            + "\nأو /start إذا كانت القائمة غير ظاهرة.",
            reply_markup=util.main_menu(False))


USEFUL_MAX = 50


async def _useful_input(update, ctx, db, uid, text):
    """The owner sends one bot username after pressing «إضافة بوت»."""
    if not db.is_admin(uid):
        await update.message.reply_text("البوتات المفيدة يديرها المالك فقط.")
        return
    if util.norm(text) in (util.MENU_WORDS + [util.BTN_MENU, util.BTN_BACK,
                                              util.BTN_PANEL]):
        await update.message.reply_text(
            "اتلغى. لا يوجد شيء اتضافت.",
            reply_markup=util.main_menu(True))
        return
    uname = util.parse_username(text)
    if not uname:
        ctx.user_data["user_await"] = ("useful", 0)
        await update.message.reply_text(
            "هذا المستخدم غير صحيح. أرسل معرف البوت مثل @MyBot أو https://t.me/MyBot، "
            "أو أرسل cancel للإلغاء.")
        return
    s = db.state["settings"]
    bots = s.setdefault("useful_bots", [])
    if any((b.get("username") or "").lower() == uname.lower() for b in bots):
        await update.message.reply_text("هذا البوت مضاف أصلاً: @%s" % uname,
                                        reply_markup=util.main_menu(True))
        return
    if len(bots) >= USEFUL_MAX:
        await update.message.reply_text(
            "القائمة وصلت الحد (%d بوت). أزل واحدًا قبل ما تضيف." % USEFUL_MAX,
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
        await update.message.reply_text("القنوات المفيدة يديرها المالك فقط.")
        return
    if util.norm(text) in (util.MENU_WORDS + [util.BTN_MENU, util.BTN_BACK,
                                              util.BTN_PANEL]):
        await update.message.reply_text(
            "اتلغى. لا يوجد شيء اتضافت.", reply_markup=util.main_menu(True))
        return
    url = util.parse_channel_link(text)
    if not url:
        ctx.user_data["user_await"] = ("usefulch", 0)
        await update.message.reply_text(
            "هذا الرابط غير صحيح. أرسل رابط القناة مثل https://t.me/mychannel "
            "أو رابط دعوة مثل https://t.me/+xxxxxxxx، أو أرسل cancel للإلغاء.")
        return
    s = db.state["settings"]
    chs = s.setdefault("useful_channels", [])
    if any((c.get("url") or "") == url for c in chs):
        await update.message.reply_text("هذه القناة مضافة أصلاً.",
                                        reply_markup=util.main_menu(True))
        return
    if len(chs) >= USEFUL_MAX:
        await update.message.reply_text(
            "القائمة وصلت الحد (%d قناة). أزل واحدة قبل ما تضيف." % USEFUL_MAX,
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
        await update.message.reply_text("الهدية متوقفة الآن.",
                                        reply_markup=util.section_kb())
        return
    now = time.time()
    if now - u.get("last_gift", 0) < 86400:
        left = int((86400 - (now - u["last_gift"])) / 3600) + 1
        await update.message.reply_text("خدت هديتك اليوم. عُد بعد %d ساعة." % left,
                                        reply_markup=util.section_kb())
        return
    u["last_gift"] = int(now)
    amount = int(s.get("gift_amount", 5))
    u["points"] = u.get("points", 0) + amount
    txt = s.get("gift_text", "هدية اليوم: {amount} نقطة").format(amount=amount)
    txt += "\nرصيدك الآن: %d نقطة" % u["points"]
    db.mark()
    await update.message.reply_text(txt, reply_markup=util.section_kb())
