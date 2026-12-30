"""The website login bot: hands a 6-digit code to the person logging in.

It runs inside the same process as the hosting bot (one Railway service, no
extra cost). The user opens it from the site with a nonce, presses Start, gets
a code, and types that code on the site.
"""
from telegram import Update
from telegram.ext import (ApplicationBuilder, CommandHandler, ContextTypes)

import auth
import config

TEXT_NEED_SITE = (
    "هذا البوت لتسجيل الدخول إلى موقع UltraHost فقط.\n"
    "افتح الموقع، اضغط «تسجيل الدخول بتليجرام»، ثم عد إلى هنا واضغط Start "
    "من نفس الزر الذي فتح هذا البوت.\n\n"
    "%s" % config.SITE_URL)


def build(db):
    """Return a started Application for the login bot, or None without a token."""
    token = config.LOGIN_BOT_TOKEN
    if not token:
        print("[login] no LOGIN_BOT_TOKEN, login bot is off", flush=True)
        return None

    async def on_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if msg is None or update.effective_user is None:
            return
        args = ctx.args or []
        nonce = args[0].strip() if args else ""
        if not nonce:
            await msg.reply_text(TEXT_NEED_SITE)
            return
        code = auth.attach_code(nonce, update.effective_user.id,
                                msg.chat_id)
        if not code:
            await msg.reply_text(
                "انتهت صلاحية طلب الدخول. ارجع إلى الموقع واضغط "
                "«تسجيل الدخول بتليجرام» من جديد.")
            return
        await msg.reply_text(
            "كود الدخول الخاص بك: %s\n\n"
            "اكتبه في الموقع خلال 10 دقائق. الكود يعمل مرة واحدة." % code)
        print("[login] code sent to %s" % update.effective_user.id, flush=True)

    async def on_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_message:
            await update.effective_message.reply_text(TEXT_NEED_SITE)

    app = (ApplicationBuilder().token(token)
           .build())
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(CommandHandler("help", on_help))
    return app
