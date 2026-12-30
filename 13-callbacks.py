import asyncio
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import cf
import config
import sites
import util
from handlers_owner import panel_kb
from db import DEFAULT_WELCOME as DB_DEFAULT_WELCOME, SITE_COST, UPLOAD_COST
from handlers_user import _syntax_check, send_files_list
from runner import extract_token

DAYS = [(1, "يوم"), (2, "يومين"), (3, "3 أيام"), (10, "10 أيام"),
        (30, "شهر"), (60, "شهرين"), (365, "سنة"), (0, "دائم")]


def _db(ctx):
    return ctx.bot_data["db"]


async def _grant(bot, db, uid, lang, days):
    u = db.user(uid)
    if not u:
        return False
    u["plan"] = "pro"
    u["pro_lang"] = lang
    u["pro_until"] = 10**10 if days == 0 else int(time.time()) + days * 86400
    u["pro_warned"] = False
    db.mark()
    label = "دائم" if days == 0 else dict(DAYS).get(days, "%d يوم" % days)
    try:
        await bot.send_message(
            uid, "مبروك! اتفعّل اشتراكك Pro %s لمدة %s.\nالآن تقدر ترفع ملفات غير محدودة "
            "وحجم حتى 20 ميجا." % (config.LANG_LABEL.get(lang, lang), label))
    except Exception:
        pass
    return True


async def _grant_site(bot, db, uid, days):
    """Website-hosting subscription, separate from the bot subscription."""
    u = db.user(uid)
    if not u:
        return False
    u["site_plan"] = "pro"
    u["site_until"] = 10**10 if days == 0 else int(time.time()) + days * 86400
    u["site_warned"] = False
    db.mark()
    label = "دائم" if days == 0 else dict(DAYS).get(days, "%d يوم" % days)
    try:
        await bot.send_message(
            uid, "مبروك! اتفعّل اشتراك استضافة المواقع لمدة %s.\n"
                 "الآن تقدر ترفع 5 مواقع، وحجم الموقع حتى 20 ميجا." % label)
    except Exception:
        pass
    return True


def _dur_kb(prefix, uid, lang):
    btns = [InlineKeyboardButton(lbl, callback_data="%s:%d:%s:%d" % (prefix, uid, lang, d))
            for d, lbl in DAYS]
    return InlineKeyboardMarkup([btns[:4], btns[4:]])


async def _do_replace(q, ctx, db, runner, uid, u):
    """Swap the pending upload into the existing entry, keeping its settings."""
    pend = ctx.user_data.pop("replace", None)
    if not pend:
        await q.message.reply_text(
            "لا يوجد ملف مستني استبدال. ارفع الملف مرة أخرى.")
        return
    idx = pend.get("idx")
    if idx is None or idx >= len(u.get("files", [])) \
            or u["files"][idx]["name"] != pend["name"]:
        try:
            os.remove(pend["tmp"])
        except OSError:
            pass
        await q.message.reply_text(
            "الملف تغيَّر من مكانه. ارفعه مرة أخرى لكي نستبدله.")
        return
    meta = u["files"][idx]
    name = meta["name"]
    was_running = runner.is_running(uid, name)
    if was_running:
        try:
            await runner.stop(uid, name)
        except Exception:
            pass
    target = os.path.join(util.user_dir(uid), name)
    try:
        os.replace(pend["tmp"], target)
        os.chmod(target, 0o644)
    except OSError as e:
        await q.message.reply_text("الاستبدال فشل: %r" % e)
        return
    meta["file_id"] = pend["file_id"]
    meta["size"] = pend["size"]
    meta["lang"] = pend["lang"]
    meta["running"] = False
    cost = ""
    if not (db.is_owner(uid) or db.pro_active(u)):
        u["points"] = u.get("points", 0) - UPLOAD_COST
        cost = "\nاتخصم %d نقطة، رصيدك الآن: %d" % (UPLOAD_COST, u["points"])
    db.mark()
    await q.message.reply_text(
        "تم استبدال %s بالنسخة الجديدة، ونفس الإعدادات فضلت كما هي.%s%s"
        % (name, "\nالنسخة القديمة كانت تعمل واتوقفت، شغّلها مرة أخرى."
           if was_running else "", cost))
    await _show_files(q, db, runner, uid, u)


async def _show_files(q, db, runner, uid, u):
    if not u["files"]:
        await _edit(q, "لا يوجد ملفات. ارفع ملف بكلمة upload.")
        return
    max_files, _ = db.limits(u)
    await _edit(q,
                "ملفاتك (%d/%s) - اضغط على أي ملف للتحكم به:"
                % (len(u["files"]), "∞" if db.pro_active(u) else str(max_files)),
                util.files_kb(u, runner, uid))


def _file_text(db, runner, uid, meta):
    running = runner.is_running(uid, meta["name"])
    txt = "الملف: %s\nالنوع: %s\nالحجم: %.1f كيلوبايت\nالحالة: %s" % (
        meta["name"], config.LANG_LABEL.get(meta["lang"], meta["lang"]),
        (meta.get("size") or 0) / 1024, "يعمل" if running else "متوقف")
    if running:
        up = runner.uptime(uid, meta["name"])
        txt += " (منذ %d دقيقة)" % max(1, up // 60)
        txt += "\nالرام: %.1f ميجا" % runner.proc_mem_mb(uid, meta["name"])
    txt += "\nالتوكن: %s" % ("مسجل" if meta.get("token") else "غير مسجَّل")
    env = meta.get("env") or {}
    if env:
        txt += "\nمتغيرات البيئة: %d" % len(env)
    sc = meta.get("sched") or {}
    if sc.get("on") or sc.get("off"):
        txt += "\nالجدولة: تشغيل %s / إيقاف %s" % (sc.get("on") or "-",
                                                sc.get("off") or "-")
    vs = meta.get("versions") or []
    if vs:
        txt += "\nنسخ احتياطية: %d (آخرها %s)" % (len(vs), vs[-1].get("d", ""))
    return txt


async def _show_file(q, db, runner, uid, u, idx):
    try:
        meta = u["files"][idx]
    except IndexError:
        await _show_files(q, db, runner, uid, u)
        return None
    await _edit(q, _file_text(db, runner, uid, meta),
                util.file_kb(idx, runner.is_running(uid, meta["name"]),
                             manual_users=meta.get("users_manual") is not None))
    return meta


async def _ai_file(q, ctx, db, runner, uid, u, idx, meta, act):
    """Ask the assistant to review one of the user's files, or to fix it."""
    import ai
    import scanner
    import handlers_user as hu

    if not ai.enabled():
        await q.message.reply_text("الذكاء الاصطناعي غير متاح الآن.")
        return
    ok, used, limit = ai.quota(db, uid, u)
    if not ok:
        await q.message.reply_text(
            "خلصت رسايل الذكاء اليوم (%d رسالة). ارجع غدًا." % limit)
        return
    name = os.path.basename(meta["name"])
    path = os.path.join(util.user_dir(uid), name)
    if not os.path.isfile(path):
        try:
            await util.ensure_files(ctx.bot, uid, u)
        except Exception:
            pass
    if not os.path.isfile(path):
        await q.message.reply_text(
            "هذا الملف غير محفوظ على السيرفر، فلا يمكن فحصه. "
            "إذا رفعته ورفضه الفحص فسبب الرفض في الرسالة التي وصلتك عند الرفع.")
        return
        return
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    if size > config.AI_MAX_FILE:
        await q.message.reply_text(
            "الملف حجمه %s، والحد الأقصى للفحص %s.\n"
            "اقسم الملف إلى أجزاء أصغر وارفع كل جزء، أو احذف الأجزاء "
            "غير المستخدمة ثم أعد المحاولة."
            % (util.fmt_size(size), util.fmt_size(config.AI_MAX_FILE)))
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            code = fh.read()
    except OSError as e:
        await q.message.reply_text("قراءة الملف فشلت: %r" % e)
        return

    parts = ai.split_chunks(code, config.AI_CHUNK)
    total = len(parts)
    used = parts[:config.AI_CHUNK_MAX]
    partial_note = ""
    if total > config.AI_CHUNK_MAX:
        partial_note = ("\nملاحظة: الملف كبير (%d جزء)، وتم فحص أهم %d جزء منه."
                        % (total, config.AI_CHUNK_MAX))
    note = await q.message.reply_text(
        ("بفحص الملف على %d جزء..." % len(used)) if act == "aicheck"
        else ("بصلّح الملف على %d جزء..." % len(used)))
    if act == "aicheck":
        report, done = [], 0
        for i, part in enumerate(used, 1):
            prompt = ("هذا الجزء %d من %d من كود بوت. اذكر المشاكل أو الأخطاء "
                      "فيه في نقاط قصيرة جدًا، دون أي كود. لو ما فيه مشاكل "
                      "قل: لا مشاكل.\n\n```\n%s\n```" % (i, len(used), part))
            try:
                out = await ai.ask([{"role": "user", "content": prompt}],
                                   agent="explain", max_tokens=600, db=db)
                report.append("الجزء %d:\n%s" % (i, out.strip()))
                done += 1
            except Exception as e:
                print("[ai] check part %d failed: %r" % (i, e), flush=True)
                report.append("الجزء %d: تعذر فحصه." % i)
            if i % 5 == 0:
                try:
                    await note.edit_text("بفحص الملف... %d/%d" % (i, len(used)))
                except Exception:
                    pass
        ai.consume(db, uid, u)
        db.mark()
        head = ("تقرير فحص %s (%s، %d جزء):" % (name, util.fmt_size(size), done))
        body = "\n\n".join(report) + partial_note
        for piece in _chunks(head + "\n\n" + body):
            await q.message.reply_text(piece)
        return

    if size > config.AI_FIX_MAX and total > 2:
        await q.message.reply_text(
            "الفحص شغال لأي ملف حتى %s، أما الإصلاح فمتاح حتى %s.\n"
            "الملف ده حجمه %s. تقدر تفحصه زي ما هو، أو تقسمه لأجزاء "
            "أصغر وتصلح كل جزء."
            % (util.fmt_size(config.AI_MAX_FILE),
               util.fmt_size(config.AI_FIX_MAX), util.fmt_size(size)))
        ai.consume(db, uid, u)
        db.mark()
        return
    if total <= 2:
        prompt = ("صلّح الأخطاء في كود هذا البوت، وأعد الملف كاملًا جاهزًا "
                  "للتشغيل داخل ```...``` دون أي شرح.\n\n```\n" + code + "\n```")
        try:
            out = await ai.ask([{"role": "user", "content": prompt}],
                               agent="fix", max_tokens=config.AI_MAX_TOKENS,
                               db=db)
        except Exception as e:
            print("[ai] fix failed: %r" % e, flush=True)
            await q.message.reply_text("الذكاء غير متاح الآن، حاول مرة أخرى.")
            return
        fixed = ai.code_block(out)
    else:
        fix_parts = ai.split_chunks(code, config.AI_FIX_CHUNK)[
            :config.AI_CHUNK_MAX]
        used = fix_parts
        try:
            await note.edit_text("بصلّح الملف على %d جزء..." % len(used))
        except Exception:
            pass
        out_parts, bad = [], 0
        for i, part in enumerate(used, 1):
            prompt = ("هذا الجزء %d من %d من ملف بوت. صلّح الأخطاء فيه فقط "
                      "وأعده كما هو بعد التصحيح داخل ``` من غير أي شرح. "
                      "لا تحذف أي سطر سليم.\n\n```\n%s\n```" % (i, len(used),
                                                                   part))
            try:
                out = await ai.ask([{"role": "user", "content": prompt}],
                                   agent="fix", max_tokens=2400, db=db)
                piece = ai.code_block(out)
                if piece.strip():
                    out_parts.append(piece if piece.endswith("\n")
                                     else piece + "\n")
                else:
                    out_parts.append(part)
                    bad += 1
            except Exception as e:
                print("[ai] fix part %d failed: %r" % (i, e), flush=True)
                out_parts.append(part)
                bad += 1
            if i % 5 == 0:
                try:
                    await note.edit_text("بصلّح الملف... %d/%d" % (i, len(used)))
                except Exception:
                    pass
        fixed = "".join(out_parts)
        if bad:
            partial_note = ("\nتنبيه: %d جزء لم يتغير لأن الذكاء لم يعدله."
                            % bad) + partial_note
    if not fixed:
        await q.message.reply_text("الذكاء مرجّعش كود. حاول مرة أخرى.")
        return
    verdict, reason = scanner.scan_text(fixed, name)
    if verdict:
        await q.message.reply_text(
            "النسخة المصححة اترفضت من الفحص الأمني: %s\nماتحفظتش." % reason)
        return
    tmp = path + ".ai"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(fixed)
        okc, out2 = await hu._syntax_check(tmp, meta.get("lang") or "python")
    except Exception as e:
        okc, out2 = False, repr(e)
    if not okc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        await q.message.reply_text(
            "الكود الذي رجع به خطأ في الصيغة، ماتحفظش:\n<code>%s</code>"
            % str(out2)[-800:], parse_mode="HTML")
        return
    base, ext = os.path.splitext(name)
    newname = "%s-fixed%s" % (base, ext or ".py")
    final = os.path.join(util.user_dir(uid), newname)
    try:
        os.replace(tmp, final)
        os.chmod(final, 0o644)
    except OSError as e:
        await q.message.reply_text("حفظ النسخة فشل: %r" % e)
        return
    sent = None
    try:
        with open(final, "rb") as fh:
            sent = await ctx.bot.send_document(
                uid, fh, filename=newname,
                caption="النسخة المصححة: %s\nلا تعمل لوحدها." % newname)
    except Exception as e:
        print("[ai] send fixed failed: %r" % e, flush=True)
    fid = sent.document.file_id if sent is not None else None
    entry = {"name": newname, "file_id": fid, "lang": meta.get("lang") or "python",
             "size": len(fixed), "added": int(time.time()), "running": False,
             "token": None}
    names = [f["name"] for f in u.get("files", [])]
    if newname in names:
        u["files"][names.index(newname)] = entry
    else:
        u["files"].append(entry)
    db.mark()
    await q.message.reply_text(
        (partial_note.strip() + "\n" if partial_note.strip() else "") +
        "النسخة المصححة اتحفظت باسم: %s\nستجدها في ملفاتي، وشغّلها لما تحب."
        % newname)


def _chunks(text, size=3800):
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
            await q.message.reply_text("لم يشترك بعد في كل القنوات:", reply_markup=util.join_kb(missing))
        else:
            plan = "Pro" if db.pro_active(u) else "الخطة المجانية"
            try:
                w = db.state["settings"]["welcome"].format(
                    name=q.from_user.first_name or "", id=uid,
                    plan=plan, points=(u or {}).get("points", 0))
            except (KeyError, IndexError, ValueError):
                w = DB_DEFAULT_WELCOME.format(
                    name=q.from_user.first_name or "", id=uid,
                    plan=plan, points=(u or {}).get("points", 0))
            await q.message.reply_text("تمام!", reply_markup=util.main_menu(db.is_admin(uid)))
            await q.message.reply_text(w)
        return

    # --- user file buttons ---
    if (db.state["settings"].get("maintenance")
            and not db.is_admin(uid)):
        await q.message.reply_text(
            db.state["settings"].get("maintenance_text")
            or "البوت قيد التحديث الآن، حاول مرة أخرى بعد قليلًا.")
        return

    if data.startswith("f:") and u:
        act, _, idx_s = data[2:].partition(":")
        if act == "replace":
            await _do_replace(q, ctx, db, runner, uid, u)
            return
        if act == "replacecancel":
            pend = ctx.user_data.pop("replace", None)
            if pend and pend.get("tmp"):
                try:
                    os.remove(pend["tmp"])
                except OSError:
                    pass
            await q.message.reply_text(
                "اتلغى الاستبدال، والنسخة القديمة كما هي.")
            await _show_files(q, db, runner, uid, u)
            return
        if act == "back":
            await _show_files(q, db, runner, uid, u)
            return
        try:
            idx = int(idx_s)
            meta = u["files"][idx]
        except (ValueError, IndexError):
            await _show_files(q, db, runner, uid, u)
            return
        if act in ("aicheck", "aifix"):
            await _ai_file(q, ctx, db, runner, uid, u, idx, meta, act)
            return
        if act == "open":
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "run":
            await util.ensure_files(ctx.bot, uid, u)
            path = os.path.join(util.user_dir(uid), meta["name"])
            ok, msg = await runner.start(uid, meta["name"], path, meta["lang"],
                                         meta.get("token"),
                                         env_vars=meta.get("env"))
            meta["running"] = ok
            db.mark()
            wh_kb = None
            if not ok and meta["lang"] == "php" and "webhook" in msg:
                wh_kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("شغّله كـ webhook",
                                         callback_data="f:wh:%d" % idx)]])
            await q.message.reply_text("%s (%s)" % (msg, meta["name"]),
                                       reply_markup=wh_kb)
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "wh":
            path = os.path.join(util.user_dir(uid), meta["name"])
            token = meta.get("token") or extract_token(path)
            if not token:
                await q.message.reply_text(
                    "لا أجد توكن البوت داخل الملف. سجّل التوكن الأول من زر "
                    "تغيير التوكن ثم حاول مرة أخرى.")
                return
            ok, msg = await runner.start_webhook(uid, meta["name"], path, token)
            if ok:
                meta["running"] = True
                meta["token"] = token
                db.mark()
            await q.message.reply_text("%s (%s)" % (msg, meta["name"]))
            if ok:
                await _show_file(q, db, runner, uid, u, idx)
        elif act == "dl":
            path = os.path.join(util.user_dir(uid), meta["name"])
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    await q.message.reply_document(
                        fh, filename=meta["name"],
                        caption="نسخة من ملفك: %s" % meta["name"])
            else:
                await q.message.reply_text("الملف غير موجود على السيرفر.")
        elif act == "stop":
            ok, msg = await runner.stop(uid, meta["name"])
            meta["running"] = False
            db.mark()
            await q.message.reply_text("%s (%s)" % (msg, meta["name"]))
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "restart":
            await util.ensure_files(ctx.bot, uid, u)
            await runner.stop(uid, meta["name"])
            path = os.path.join(util.user_dir(uid), meta["name"])
            ok, msg = await runner.start(uid, meta["name"], path, meta["lang"],
                                         meta.get("token"),
                                         env_vars=meta.get("env"))
            meta["running"] = ok
            db.mark()
            await q.message.reply_text("%s (%s)" % (msg, meta["name"]))
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "logs":
            import html as _html
            runner.truncate_log(uid, meta["name"])
            txt = _html.escape(runner.tail_log(uid, meta["name"]), quote=False)
            await q.message.reply_text("<pre>%s</pre>" % txt, parse_mode="HTML")
        elif act == "uset":
            ctx.user_data["user_await"] = ("uset", idx)
            await q.message.reply_text(
                "أرسل الرقم التي تريد يظهر في ملف %s.\n"
                "مثال: 115\n"
                "هذا الرقم سيبقى ظاهر إلى أن ترجعه للعدّ التلقائي."
                % meta["name"])
        elif act == "uauto":
            meta.pop("users_manual", None)
            db.mark()
            await q.message.reply_text(
                "رجعت للعدّ التلقائي في %s." % meta["name"])
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "env":
            env = meta.setdefault("env", {})
            lines = ["متغيرات البيئة لـ %s:" % meta["name"], ""]
            if env:
                for k2, v2 in env.items():
                    lines.append("%s = %s" % (k2, util.mask_value(v2)))
            else:
                lines.append("لا توجد متغيرات بعد.")
            lines.append("")
            lines.append("المتغيرات بتوصل للبوت كمتغيرات بيئة وقت التشغيل، "
                         "وتفضل محفوظة بعد إعادة التشغيل.")
            rows = []
            for i2, k2 in enumerate(list(env.keys())[:10]):
                rows.append([InlineKeyboardButton(
                    "مسح %s" % k2, callback_data="f:envdel:%d" % (idx * 100 + i2))])
            rows.append([InlineKeyboardButton("إضافة متغير",
                                              callback_data="f:envadd:%d" % idx)])
            rows.append([InlineKeyboardButton("رجوع", callback_data="f:open:%d" % idx)])
            await _edit(q, "\n".join(lines), InlineKeyboardMarkup(rows))
        elif act == "envadd":
            ctx.user_data["user_await"] = ("env", idx)
            await q.message.reply_text(
                "أرسل المتغير بالشكل التالي في رسالة واحدة:\n"
                "NAME=VALUE\n\n"
                "مثال: API_KEY=abc123\n"
                "أول ما يتحفظ هحذف رسالتك من الشات لكي القيمة متفضلش مكشوفة، "
                "وبعدها هتحتاج تعيد تشغيل البوت لكي يقراها.")
        elif act == "envdel":
            fi2, ki2 = divmod(idx, 100)
            try:
                m2 = u["files"][fi2]
                env2 = m2.setdefault("env", {})
                key2 = list(env2.keys())[ki2]
                env2.pop(key2, None)
                db.mark()
                await q.message.reply_text(
                    "اتمسح المتغير %s من %s. إعادة تشغيل البوت تطبّق التغيير."
                    % (key2, m2["name"]))
            except (IndexError, KeyError):
                await q.message.reply_text("المتغير غير موجود خلاص.")
            await _show_file(q, db, runner, uid, u, fi2)
        elif act == "sched":
            sc = meta.setdefault("sched", {})
            txt = ("الجدولة لـ %s (بتوقيت مصر):\n"
                   "التشغيل: %s\nالإيقاف: %s\n\n"
                   "إذا حددت وقت الإيقاف فقط، يتوقف البوت في هذا الوقت ويبقى متوقفًا."
                   % (meta["name"], sc.get("on") or "غير محدد",
                      sc.get("off") or "غير محدد"))
            rows = [[InlineKeyboardButton("حدد وقت التشغيل",
                                          callback_data="f:schedon:%d" % idx),
                     InlineKeyboardButton("حدد وقت الإيقاف",
                                          callback_data="f:schedoff:%d" % idx)],
                    [InlineKeyboardButton("إلغاء الجدولة",
                                          callback_data="f:schedclr:%d" % idx)],
                    [InlineKeyboardButton("رجوع", callback_data="f:open:%d" % idx)]]
            await _edit(q, txt, InlineKeyboardMarkup(rows))
        elif act in ("schedon", "schedoff"):
            which = "on" if act == "schedon" else "off"
            ctx.user_data["user_await"] = ("sched", idx, which)
            await q.message.reply_text(
                "أرسل الوقت بالشكل التالي: HH:MM\n"
                "مثال: 07:30 أو 23:00\n"
                "الوقت بتوقيت مصر (القاهرة).")
        elif act == "schedclr":
            meta["sched"] = {}
            db.mark()
            await q.message.reply_text("اتلغت الجدولة لـ %s." % meta["name"])
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "vers":
            vs = meta.get("versions") or []
            rows = []
            for i2, v2 in enumerate(reversed(vs)):
                real = len(vs) - 1 - i2
                rows.append([InlineKeyboardButton(
                    "استرجاع نسخة %s" % v2.get("d", ""),
                    callback_data="f:versr:%d" % (idx * 100 + real))])
            rows.append([InlineKeyboardButton("خد نسخة احتياطية الآن",
                                              callback_data="f:versnew:%d" % idx)])
            rows.append([InlineKeyboardButton("رجوع", callback_data="f:open:%d" % idx)])
            txt = ("النسخ الاحتياطية لـ %s:\n" % meta["name"]
                   + ("فيها %d نسخة محفوظة في شاتك مع البوت. "
                      "اضغط على أي نسخة لاسترجاعها." % len(vs) if vs
                      else "لا توجد نسخ محفوظة بعد. البوت يستهلك نسخة كل يوم تلقائيًا، "
                           "أو خد واحدة الآن."))
            await _edit(q, txt, InlineKeyboardMarkup(rows))
        elif act == "versnew":
            ok = await util.backup_file(ctx.bot, db, uid, u, meta)
            await q.message.reply_text(
                "اتاخدت نسخة احتياطية لـ %s." % meta["name"] if ok
                else "لا أستطيع آخذ نسخة الآن. حاول مرة أخرى.")
            await _show_file(q, db, runner, uid, u, idx)
        elif act == "versr":
            fi2, vi2 = divmod(idx, 100)
            try:
                m2 = u["files"][fi2]
                v2 = (m2.get("versions") or [])[vi2]
            except (IndexError, KeyError):
                await q.message.reply_text("هذه النسخة غير موجودة.")
                return
            try:
                await util.download_file(ctx.bot, uid, v2["fid"], m2["name"])
            except Exception as e:
                print("[backup] restore failed: %r" % (e,), flush=True)
                await q.message.reply_text(
                    "لا أستطيع أنزّل هذه النسخة. جرّب نسخة تانية أو ارفع الملف مرة أخرى.")
                return
            m2["token"] = m2.get("token") or extract_token(
                os.path.join(util.user_dir(uid), m2["name"]))
            db.mark()
            was_running = runner.is_running(uid, m2["name"])
            if was_running:
                await runner.stop(uid, m2["name"])
                path2 = os.path.join(util.user_dir(uid), m2["name"])
                await runner.start(uid, m2["name"], path2, m2["lang"],
                                   m2.get("token"), env_vars=m2.get("env"))
            await q.message.reply_text(
                "رجّعت نسخة %s لـ %s%s."
                % (v2.get("d", ""), m2["name"],
                   " وشغّلته مرة أخرى" if was_running else ""))
            await _show_file(q, db, runner, uid, u, fi2)
        elif act == "check":
            await util.ensure_files(ctx.bot, uid, u)
            path = os.path.join(util.user_dir(uid), meta["name"])
            import html as _html
            ok, out = await _syntax_check(path, meta["lang"])
            if ok:
                await q.message.reply_text("الملف %s سليم، لا يحتوي على أخطاء." % meta["name"])
            else:
                await q.message.reply_text(
                    "في خطأ في %s:\n<code>%s</code>"
                    % (_html.escape(meta["name"], quote=False),
                       _html.escape(out[-1500:], quote=False)), parse_mode="HTML")
        elif act == "token":
            ctx.user_data["user_await"] = ("token", idx)
            await q.message.reply_text(
                "أرسل التوكن الجديد للبوت هذا (من BotFather، شكله: 123456:ABC...).\n"
                "سيُسجَّل للملف %s ويُستبدل داخله إذا وجدنا توكن قديم." % meta["name"])
        elif act == "del":
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("حذف نهائي", callback_data="f:delc:%d" % idx),
                InlineKeyboardButton("رجوع", callback_data="f:open:%d" % idx)]])
            await _edit(q, "متأكد إنك تريد تمسح %s؟" % meta["name"], kb)
        elif act == "delc":
            if runner.is_running(uid, meta["name"]):
                await runner.stop(uid, meta["name"])
            u["files"].pop(idx)
            db.mark()
            try:
                os.remove(os.path.join(util.user_dir(uid), meta["name"]))
            except OSError:
                pass
            await q.message.reply_text("اتمسح: %s" % meta["name"])
            await _show_files(q, db, runner, uid, u)
        return

    # --- useful bots (owner-managed list) ---
    if data.startswith("us:"):
        act, _, uname = data[3:].partition(":")
        if not db.is_admin(uid):
            await q.message.reply_text("البوتات المفيدة يديرها المالك فقط.")
            return
        s = db.state["settings"]
        bots = s.setdefault("useful_bots", [])
        if act == "add":
            ctx.user_data["user_await"] = ("useful", 0)
            await q.message.reply_text(
                "أرسل معرف البوت التي تريد تضيفه، مثل @MyBot أو https://t.me/MyBot.\n"
                "أو أرسل cancel للإلغاء.")
            return
        if act == "del":
            keep = [b for b in bots
                    if (b.get("username") or "").lower() != uname.lower()]
            if len(keep) == len(bots):
                await q.message.reply_text("البوت غير موجود في القائمة.")
                return
            s["useful_bots"] = keep
            db.mark()
            await _edit(q, util.useful_text(keep, True),
                        util.useful_kb(keep, True))
            return
        return

    # --- useful channels (owner-managed list) ---
    if data.startswith("uc:"):
        act, _, cid = data[3:].partition(":")
        if not db.is_admin(uid):
            await q.message.reply_text("القنوات المفيدة يديرها المالك فقط.")
            return
        s = db.state["settings"]
        chs = s.setdefault("useful_channels", [])
        if act == "add":
            ctx.user_data["user_await"] = ("usefulch", 0)
            await q.message.reply_text(
                "أرسل رابط القناة، مثل https://t.me/mychannel "
                "أو رابط دعوة مثل https://t.me/+xxxxxxxx.\n"
                "أو أرسل cancel للإلغاء.")
            return
        if act == "del":
            keep = [c for c in chs if str(c.get("cid") or 0) != str(cid)]
            if len(keep) == len(chs):
                await q.message.reply_text("القناة غير موجودة في القائمة.")
                return
            s["useful_channels"] = keep
            db.mark()
            await _edit(q, util.channels_text(keep, True),
                        util.channels_kb(keep, True))
            return
        return

    if data == "up:bot":
        await q.message.reply_text(
            "أرسل ملف البوت كـ Document (وليس نصًا): بايثون (.py) أو PHP (.php).\n"
            "الملف بيتفحص الأول، وبعدها ستجده في ملفاتي وتشغّله بنفسك.")
        return

    # --- sites ---
    if data.startswith("site:") and u:
        import cf
        import sites
        parts_s = data.split(":")
        act = parts_s[1] if len(parts_s) > 1 else ""
        if act == "new":
            ctx.user_data["user_await"] = ("site", 0)
            await q.message.reply_text(
                "أرسل ملف الموقع الآن:\n"
                "- ملف zip يحتوي على index.html (وملفات CSS والصور معاه)، أو\n"
                "- ملف HTML واحد.\n\n"
                "الموقع سيُشغَّل مباشرة وستحصل على رابط جاهز، والتكلفة %d نقطة.\n"
                "إذا كان الموقع PHP ف سيُشغَّل تلقائيًا على السيرفر." % SITE_COST)
            return
        if act == "link" and len(parts_s) == 3:
            for s_ in u.get("sites", []):
                if s_["id"] == parts_s[2]:
                    await q.message.reply_text(sites.public_url(uid, s_))
                    return
            await q.message.reply_text("الموقع غير موجود.")
            return
        if act == "del" and len(parts_s) == 3:
            site = None
            for s_ in u.get("sites", []):
                if s_["id"] == parts_s[2]:
                    site = s_
            if not site:
                await q.message.reply_text("الموقع غير موجود.")
                return
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("حذف نهائي",
                                     callback_data="site:delc:%s" % site["id"]),
                InlineKeyboardButton("إلغاء", callback_data="site:no")]])
            await q.message.reply_text(
                "متأكد إنك تريد تمسح موقع %s؟ الرابط سيتوقف خلاص." % site["name"],
                reply_markup=kb)
            return
        if act == "delc" and len(parts_s) == 3:
            target = next((x for x in u.get("sites", [])
                           if x.get("id") == parts_s[2]), None)
            if target and target.get("cf_project"):
                try:
                    await cf.delete_project(target["cf_project"])
                except Exception as e:
                    print("[sites] cf delete failed: %r" % e, flush=True)
            removed = sites.remove_site(u, uid, parts_s[2])
            if removed:
                db.mark()
                await q.message.reply_text("الموقع %s اتمسح." % removed["name"])
            else:
                await q.message.reply_text("الموقع غير موجود.")
            return
        if act == "no":
            await q.message.reply_text("اتلغى الحذف.")
            return

    # --- pro: two separate subscriptions ---
    if data == "pro:bots" and u:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("بايثون", callback_data="pro:lang:python"),
            InlineKeyboardButton("PHP", callback_data="pro:lang:php")]])
        await q.message.reply_text(
            "اشتراك البوتات: ملفات بلا حدود وحجم الملف حتى 20 ميجا.\n"
            "اختر لغة بوتاتك:", reply_markup=kb)
        return

    if data == "pro:site" and u:
        if db.site_active(u):
            left = max(0, int((u["site_until"] - time.time()) // 86400))
            await q.message.reply_text(
                "اشتراك استضافة المواقع يعمل عندك، متبقٍ %d يوم.\n"
                "تقدر ترفع 5 مواقع وحجم الموقع حتى 20 ميجا." % left)
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("التواصل مع المطور",
                                 url="https://t.me/AhmedWaelOmran01")]])
        await q.message.reply_text(
            "اشتراك استضافة المواقع:\n\n"
            "• 5 مواقع بدل موقع واحد في الخطة المجانية\n"
            "• حجم الموقع حتى 20 ميجا بدل 3 ميجا\n"
            "• رابط مباشر لكل موقع، ودعم PHP\n"
            "• مدة وتاريخ انتهاء مستقلين عن اشتراك البوتات\n\n"
            "للتفعيل تواصل مع المطور مباشرة وهو سيفعّله لك في دقايق:",
            reply_markup=kb)
        return

    # --- pro: user picks a language, gets the developer's contact ---
    if data.startswith("pro:lang:") and u:
        lang = data.split(":")[-1]
        if db.pro_active(u) and u.get("pro_lang") == lang:
            await q.message.reply_text("اشتراكك Pro %s يعمل أصلاً." % config.LANG_LABEL.get(lang, ""))
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("التواصل مع المطور",
                                 url="https://t.me/AhmedWaelOmran01")]])
        await q.message.reply_text(
            "اشتراك البوتات %s - التي تحصل عليها فعلياً:\n\n"
            "• ملفات بلا حدود بدل 3 ملفات في الخطة المجانية\n"
            "• حجم الملف حتى 20 ميجا بدل 1 ميجا\n"
            "• مساحة أكبر لبوتاتك على السيرفر\n"
            "• اشتراك مستقل بتاريخ انتهاء تلقائيًا، غير اشتراك المواقع\n\n"
            "• تقدر تجدد أو توقف وقت ما تحب\n\n"
            "للتفعيل تواصل مع المطور مباشرة وهو سيفعّله لك في دقايق:"
            % config.LANG_LABEL.get(lang, ""), reply_markup=kb)
        return

    # --- owner: broadcast confirm ---
    if data.startswith("own:"):
        if not db.is_owner(uid):
            await q.message.reply_text("للمالك فقط.")
            return
        parts = data.split(":")
        act = parts[1] if parts[1] != "bc" else "bc:" + parts[2]
        if act in ("bc:send", "bc:sendpin"):
            text = ctx.user_data.pop("bc_text", None)
            if not text:
                await q.message.reply_text("لا يوجد رسالة محفوظة.")
                return
            pin = act == "bc:sendpin"
            await q.message.reply_text(
                "بدأت الإرسال لـ %d مستخدم%s.\nهبلغك هنا لما يخلص."
                % (len(db.state["users"]),
                   "، وهثبّت الرسالة في كل محادثة" if pin else ""))
            asyncio.ensure_future(_broadcast(ctx.bot, db, q.message.chat_id,
                                             text, pin))
        elif act == "bc:cancel":
            ctx.user_data.pop("bc_text", None)
            await q.message.reply_text("اتلغت.")
        return


async def _broadcast(bot, db, owner_chat, text, pin):
    """Send one message to every user, optionally pinning it in each chat."""
    ok = fail = pinned = pin_fail = 0
    for k, x in list(db.state["users"].items()):
        if x.get("blocked"):
            continue
        try:
            m = await bot.send_message(int(k), text)
            ok += 1
            if pin:
                try:
                    await bot.pin_chat_message(int(k), m.message_id,
                                               disable_notification=True)
                    pinned += 1
                except Exception:
                    pin_fail += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.06)
    summary = "خلصت الإرسال: %d وصل، %d فشل." % (ok, fail)
    if pin:
        summary += "\nاتثبتت في %d محادثة، والتثبيت فشل في %d." % (pinned, pin_fail)
    try:
        await bot.send_message(owner_chat, summary)
    except Exception:
        pass


async def _edit(q, text, kb=None, html=False):
    try:
        await q.message.edit_text(text, reply_markup=kb,
                                  parse_mode="HTML" if html else None)
    except Exception as e:
        if "not modified" not in str(e).lower():
            raise


def _back_kb(data):
    return InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data=data)]])


async def _panel_text(db):
    users = db.state["users"]
    pro = sum(1 for u in users.values() if db.pro_active(u))
    return "لوحة التحكم\n%d مستخدم | %d Pro" % (len(users), pro)


async def on_callback_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """u:* and o:* — control-card and panel callbacks. All navigation edits in place."""
    db = _db(ctx)
    runner = ctx.bot_data["runner"]
    q = update.callback_query
    uid = q.from_user.id
    data = q.data or ""
    await q.answer()
    if not db.is_admin(uid):
        await q.message.reply_text("لوحة التحكم للمالك والمشرفين فقط.")
        return
    parts = data.split(":")
    act = parts[1]

    if data.startswith("u:"):
        t_uid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        tu = db.user(t_uid)

        async def show_card():
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Pro بوتات", callback_data="u:pro:%d" % t_uid),
                 InlineKeyboardButton("Pro مواقع", callback_data="u:spro:%d" % t_uid)],
                [InlineKeyboardButton("إلغاء Pro بوتات", callback_data="u:revoke:%d" % t_uid),
                 InlineKeyboardButton("إلغاء Pro مواقع", callback_data="u:srevoke:%d" % t_uid)],
                [InlineKeyboardButton("حظر/فك", callback_data="u:%s:%d" % (
                    "unblock" if tu.get("blocked") else "block", t_uid)),
                 InlineKeyboardButton("ملفاته", callback_data="u:files:%d" % t_uid)]])
            await _edit(q,
                "الاسم: %s\nاليوزر: @%s\nالرقم: <code>%d</code>\n"
                "اشتراك البوتات: %s\nاشتراك المواقع: %s\n%d ملف | %d موقع | %d دعوة"
                % (tu["name"], tu.get("username") or "—", t_uid,
                   util.fmt_plan(db, tu), util.fmt_site_plan(db, tu),
                   len(tu.get("files", [])), len(tu.get("sites", [])),
                   tu.get("refs", 0)),
                kb, html=True)

        if act in ("pro", "prolang", "produr", "revoke", "spro", "sprodur",
                   "srevoke", "block", "unblock", "files", "card", "back"):
            if act == "card" and tu:
                await show_card()
            elif act == "back" and tu:
                await show_card()
            elif act == "pro":
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("بايثون", callback_data="u:prolang:%d:python" % t_uid),
                    InlineKeyboardButton("PHP", callback_data="u:prolang:%d:php" % t_uid)],
                    [InlineKeyboardButton("رجوع", callback_data="u:back:%d" % t_uid)]])
                await _edit(q, "Pro لأنهي لغة؟", kb)
            elif act == "prolang":
                btns = [InlineKeyboardButton(lbl, callback_data="u:produr:%d:%s:%d" % (t_uid, parts[3], d))
                        for d, lbl in DAYS]
                kb = InlineKeyboardMarkup([btns[:4], btns[4:],
                    [InlineKeyboardButton("رجوع", callback_data="u:back:%d" % t_uid)]])
                await _edit(q, "المدة؟", kb)
            elif act == "produr":
                if await _grant(ctx.bot, db, t_uid, parts[3], int(parts[4])):
                    await show_card()
            elif act == "spro":
                btns = [InlineKeyboardButton(lbl, callback_data="u:sprodur:%d:%d" % (t_uid, d))
                        for d, lbl in DAYS]
                kb = InlineKeyboardMarkup([btns[:4], btns[4:],
                    [InlineKeyboardButton("رجوع", callback_data="u:back:%d" % t_uid)]])
                await _edit(q, "مدة اشتراك استضافة المواقع؟", kb)
            elif act == "sprodur":
                if await _grant_site(ctx.bot, db, t_uid, int(parts[3])):
                    await show_card()
            elif act == "srevoke" and tu:
                tu["site_plan"], tu["site_until"] = "free", 0
                db.mark()
                try:
                    await ctx.bot.send_message(
                        t_uid, "انتهى اشتراك Pro لاستضافة المواقع ورجعت للخطة المجانية: "
                               "موقع واحد بحجم 3 ميجا. المواقع المرفوعة ما زالت تعمل.")
                except Exception:
                    pass
                await show_card()
            elif act == "revoke" and tu:
                tu["plan"], tu["pro_until"], tu["pro_lang"] = "free", 0, None
                db.mark()
                try:
                    await ctx.bot.send_message(
                        t_uid, "انتهى اشتراك Pro للبوتات ورجعت للخطة المجانية: "
                               "3 ملفات بحجم 1 ميجا، و30 رسالة ذكاء اصطناعي يوميًا.")
                except Exception:
                    pass
                await show_card()
            elif act in ("block", "unblock") and tu:
                tu["blocked"] = (act == "block")
                if tu["blocked"]:
                    await runner.stop_all(t_uid)
                    for m in tu.get("files", []):
                        m["running"] = False
                db.mark()
                await show_card()
            elif act == "files" and tu:
                files = "\n".join("• %s (%s%s)" % (
                    f["name"], f["lang"],
                    " - يعمل" if runner.is_running(t_uid, f["name"]) else "")
                    for f in tu.get("files", [])) or "لا يوجد ملفات"
                await _edit(q, "ملفات %s:\n%s" % (tu["name"], files),
                            _back_kb("u:back:%d" % t_uid))
        return

    # --- o:* panel ops ---
    s = db.state["settings"]
    owner_only = {"ch", "chadd", "chdel", "rename", "welcome", "gift", "gift:tog",
                  "gift:type", "admins", "adm:add", "adm:del", "notify", "maint",
                  "blocked", "search", "autorestart", "mainttext"}
    if act in owner_only and not db.is_owner(uid):
        await q.message.reply_text("هذه للمالك فقط.")
        return

    if act == "back":
        await _edit(q, await _panel_text(db), panel_kb(db))
    elif act == "stats":
        users = db.state["users"]
        today = int(time.time()) - 86400
        new_today = sum(1 for x in users.values() if x.get("joined", 0) > today)
        files = sum(len(x.get("files", [])) for x in users.values())
        pro = sum(1 for x in users.values() if db.pro_active(x))
        refs = sum(x.get("refs", 0) for x in users.values())
        boot = ctx.bot_data.get("boot_ts", time.time())
        up_min = int(time.time() - boot) // 60
        await _edit(q,
            "الإحصائيات:\nالمستخدمون: %d (+%d اليوم)\nPro: %d\n"
            "بوتات تعمل الآن: %d\nإجمالي الملفات: %d\nدعوات: %d\n"
            "مدة تشغيل السيرفر: %d ساعة %d دقيقة"
            % (len(users), new_today, pro, runner.running_count(), files, refs,
               up_min // 60, up_min % 60),
            _back_kb("o:back"))
    elif act == "blocked":
        rows = []
        for k, x in db.state["users"].items():
            if x.get("blocked"):
                rows.append([InlineKeyboardButton(
                    "%s (@%s)" % (x["name"][:20], x.get("username") or "—"),
                    callback_data="u:card:%s" % k)])
        txt = "المحظورون: %d" % len(rows) if rows else "لا يوجد محظورين."
        rows.append([InlineKeyboardButton("رجوع", callback_data="o:back")])
        await _edit(q, txt, InlineKeyboardMarkup(rows))
    elif act == "search":
        ctx.user_data["await"] = "user_search"
        await _edit(q, "أرسل ID أو يوزر أو جزء من اسم المستخدم الذي تبحث عنه:",
                    _back_kb("o:back"))
    elif act == "autorestart":
        s["auto_restart"] = not s.get("auto_restart", True)
        runner.auto_restart = s["auto_restart"]
        db.mark()
        await _edit(q, await _panel_text(db), panel_kb(db))
    elif act == "users":
        users = db.state["users"]
        rows = []
        recent = sorted(users.items(), key=lambda kv: kv[1].get("joined", 0), reverse=True)[:15]
        for k, x in recent:
            rows.append([InlineKeyboardButton(
                "%s%s (@%s)" % ("Pro: " if db.pro_active(x) else "", x["name"][:20],
                                x.get("username") or "—"),
                callback_data="u:card:%s" % k)])
        rows.append([InlineKeyboardButton("رجوع", callback_data="o:back")])
        await _edit(q, "آخر المستخدمين:", InlineKeyboardMarkup(rows))
    elif act == "bc":
        ctx.user_data["await"] = "broadcast"
        await _edit(q, "أرسل الرسالة التي تريد توصل لكل المستخدمين:", _back_kb("o:back"))
    elif act == "prouser":
        ctx.user_data["await"] = "pro_user"
        await _edit(q, "أرسل معرف الشخص (بالـ @) أو رقمه (ID) لكي تفعّل له Pro:",
                    _back_kb("o:back"))
    elif act == "prousersite":
        ctx.user_data["await"] = "pro_user_site"
        await _edit(q, "أرسل معرف الشخص (بالـ @) أو رقمه (ID) لكي تفعّل له "
                       "اشتراك استضافة المواقع:", _back_kb("o:back"))
    elif act == "ch":
        rows = [[InlineKeyboardButton("حذف %s" % (e.get("title") if isinstance(e, dict) else e),
                                      callback_data="o:chdel:%d" % i)]
                for i, e in enumerate(s["forced_channels"])]
        rows.append([InlineKeyboardButton("إضافة قناة أو جروب", callback_data="o:chadd")])
        rows.append([InlineKeyboardButton("رجوع", callback_data="o:back")])
        await _edit(q, "قنوات الاشتراك الإجباري (%d):" % len(s["forced_channels"]),
                    InlineKeyboardMarkup(rows))
    elif act == "chadd":
        ctx.user_data["await"] = "add_channel"
        await _edit(q, "أرسل رابط القناة أو الجروب (مثال https://t.me/mychannel).\n"
                       "شرط: البوت يكون أدمن فيها لكي يقدر يتأكد من الاشتراك.",
                    _back_kb("o:back"))
    elif act == "chdel":
        try:
            s["forced_channels"].pop(int(parts[2]))
            db.mark()
        except (ValueError, IndexError):
            pass
        rows = [[InlineKeyboardButton("حذف %s" % (e.get("title") if isinstance(e, dict) else e),
                                      callback_data="o:chdel:%d" % i)]
                for i, e in enumerate(s["forced_channels"])]
        rows.append([InlineKeyboardButton("إضافة قناة أو جروب", callback_data="o:chadd")])
        rows.append([InlineKeyboardButton("رجوع", callback_data="o:back")])
        await _edit(q, "قنوات الاشتراك الإجباري (%d):" % len(s["forced_channels"]),
                    InlineKeyboardMarkup(rows))
    elif act == "rename":
        ctx.user_data["await"] = "rename"
        await _edit(q, "أرسل الاسم الجديد للبوت:", _back_kb("o:back"))
    elif act == "welcome":
        ctx.user_data["await"] = "welcome"
        await _edit(q,
            "رسالة الترحيب الحالية:\n%s\n\nأرسل الجديدة ({name} = الاسم، {id} = الرقم،"
            " {plan} = الخطة، {points} = النقاط):" % s["welcome"],
            _back_kb("o:back"))
    elif data == "o:gift":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("الهدية: %s" % ("تعمل" if s["gift_enabled"] else "متوقفة"),
                                  callback_data="o:gift:tog"),
             InlineKeyboardButton("القيمة: %s نقطة" % s["gift_amount"],
                                  callback_data="o:gift:amt")],
            [InlineKeyboardButton("رجوع", callback_data="o:back")]])
        await _edit(q, "إعدادات الهدية اليومية (نقاط):", kb)
    elif data.startswith("o:gift:"):
        sub = parts[2]
        if sub == "tog":
            s["gift_enabled"] = not s["gift_enabled"]
            db.mark()
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("الهدية: %s" % ("تعمل" if s["gift_enabled"] else "متوقفة"),
                                      callback_data="o:gift:tog"),
                 InlineKeyboardButton("القيمة: %s نقطة" % s["gift_amount"],
                                      callback_data="o:gift:amt")],
                [InlineKeyboardButton("رجوع", callback_data="o:back")]])
            await _edit(q, "إعدادات الهدية اليومية (نقاط):", kb)
        elif sub == "amt":
            ctx.user_data["await"] = "gift_amount"
            await _edit(q, "أرسل القيمة (رقم):", _back_kb("o:back"))
    elif act == "admins":
        rows = []
        for a in db.state["admins"]:
            au = db.user(a)
            rows.append([InlineKeyboardButton("حذف %s" % (au["name"] if au else a),
                                              callback_data="o:adm:del:%d" % a)])
        rows.append([InlineKeyboardButton("إضافة مشرف", callback_data="o:adm:add")])
        rows.append([InlineKeyboardButton("رجوع", callback_data="o:back")])
        await _edit(q, "المشرفون (%d):" % len(db.state["admins"]),
                    InlineKeyboardMarkup(rows))
    elif act == "adm":
        if parts[2] == "add":
            ctx.user_data["await"] = "add_admin"
            await _edit(q, "أرسل معرف المشرف الجديد (بالـ @) أو رقمه:", _back_kb("o:back"))
        elif parts[2] == "del":
            try:
                db.state["admins"].remove(int(parts[3]))
                db.mark()
            except (ValueError, IndexError):
                pass
            rows = []
            for a in db.state["admins"]:
                au = db.user(a)
                rows.append([InlineKeyboardButton("حذف %s" % (au["name"] if au else a),
                                                  callback_data="o:adm:del:%d" % a)])
            rows.append([InlineKeyboardButton("إضافة مشرف", callback_data="o:adm:add")])
            rows.append([InlineKeyboardButton("رجوع", callback_data="o:back")])
            await _edit(q, "المشرفون (%d):" % len(db.state["admins"]),
                        InlineKeyboardMarkup(rows))
    elif act == "notify":
        s["join_notify"] = not s["join_notify"]
        db.mark()
        await _edit(q, await _panel_text(db), panel_kb(db))
    elif act == "maint":
        s["maintenance"] = not s["maintenance"]
        db.mark()
        await _edit(q, await _panel_text(db), panel_kb(db))
    elif act == "mainttext":
        ctx.user_data["await"] = "maint_text"
        await _edit(q, "أرسل نص رسالة الصيانة الجديدة:",
                    _back_kb("o:back"))
