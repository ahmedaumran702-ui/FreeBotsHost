import asyncio
import os

from aiohttp import web
from telegram import BotCommand, BotCommandScopeChat, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import callbacks
import config
import handlers_owner
import handlers_user
from db import DB
from runner import Runner


async def refresh_commands(bot, owner):
    base = [BotCommand("start", "تشغيل البوت"),
            BotCommand("about", "عن البوت")]
    await bot.set_my_commands(base)
    if owner:
        try:
            await bot.set_my_commands(
                base + [BotCommand("panel", "لوحة التحكم")],
                scope=BotCommandScopeChat(owner))
        except Exception as e:
            print("[bot] owner scope commands failed: %r" % e, flush=True)


async def cmd_claim(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db = ctx.bot_data["db"]
    if config.SETUP_SECRET and ctx.args and ctx.args[0] == config.SETUP_SECRET:
        db.state["owner"] = update.effective_user.id
        db.mark()
        await db.save(force=True)
        await refresh_commands(ctx.bot, update.effective_user.id)
        await update.message.reply_text("✅ إنت دلوقتي مالك البوت.")
        await handlers_owner.show_panel(update.message, db)
    else:
        await update.message.reply_text("❌ الرمز غلط.")


async def _health(request):
    return web.Response(text="ok")


async def post_init(app: Application):
    db: DB = app.bot_data["db"]
    runner: Runner = app.bot_data["runner"]
    db.set_bot(app.bot)
    await db.load()
    await refresh_commands(app.bot, db.state.get("owner"))

    webapp = web.Application()
    webapp.router.add_get("/", _health)
    webapp.router.add_get("/health", _health)
    wr = web.AppRunner(webapp)
    await wr.setup()
    site = web.TCPSite(wr, "0.0.0.0", config.PORT)
    await site.start()
    print("[bot] health on port %d" % config.PORT, flush=True)

    async def save_loop():
        while True:
            await asyncio.sleep(20)
            await db.save()
            for k in list(db.state["users"].keys()):
                runner.truncate_log(int(k))
    asyncio.ensure_future(save_loop())

    async def resume():
        await asyncio.sleep(5)
        for k, u in list(db.state["users"].items()):
            if u.get("running") and u.get("main") and not u.get("blocked"):
                uid = int(k)
                try:
                    import util
                    await util.ensure_files(app.bot, uid, u)
                    path = os.path.join(util.user_dir(uid), u["main"])
                    ok, _ = await runner.start(uid, path, util.lang_of(u["main"]), u["main"])
                    if not ok:
                        u["running"] = False
                except Exception as e:
                    print("[resume] %s failed: %r" % (k, e), flush=True)
        owner = db.state.get("owner")
        if owner:
            try:
                await app.bot.send_message(owner, "🔁 البوت اشتغل / اتعمله ريستارت. "
                                           "البوتات اللي كانت شغالة رجعت تشتغل.")
            except Exception:
                pass
    asyncio.ensure_future(resume())


async def post_shutdown(app: Application):
    await app.bot_data["db"].save(force=True)


def main():
    db = DB()
    app = Application.builder().token(config.BOT_TOKEN).build()

    async def notify(uid, text):
        try:
            await app.bot.send_message(uid, text)
        except Exception:
            pass

    app.bot_data["db"] = db
    app.bot_data["runner"] = Runner(notify)

    app.add_handler(CommandHandler("start", handlers_user.cmd_start))
    app.add_handler(CommandHandler("claim", cmd_claim))
    app.add_handler(CommandHandler("about", handlers_user.cmd_about))

    async def cmd_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        db2 = ctx.bot_data["db"]
        if db2.is_admin(update.effective_user.id):
            await handlers_owner.show_panel(update.message, db2)
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   handlers_owner.owner_text), group=0)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   handlers_user.on_text), group=1)
    app.add_handler(MessageHandler(filters.Document.ALL,
                                   handlers_user.on_document), group=1)
    app.add_handler(CallbackQueryHandler(callbacks.on_callback,
                                         pattern=r"^(sub|f|pro|own):"), group=1)
    app.add_handler(CallbackQueryHandler(callbacks.on_callback_admin,
                                         pattern=r"^(u|o):"), group=1)

    app.post_init = post_init
    app.post_shutdown = post_shutdown
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
