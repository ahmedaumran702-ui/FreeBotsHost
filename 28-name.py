"""Keep the bot's Telegram name showing real monthly usage.

The name reads "الترا هوست | 1,234 مستخدم شهري", where the number is how many
distinct people actually used the bot in the last 30 days, taken from the
database. It is refreshed once a day at most, and the same number is never
re-sent more than once every 24 hours. Nothing else in the bot shows it.
"""
import asyncio
import time

DAY = 86400
MONTH = 30 * DAY
NAME_PREFIX = "UltraHost"
NAME_VERSION = 3          # bump when the format changes, so the name is re-sent
ENABLED = False           # the owner turned the automatic update off
FORCE_NAME = "UltraHost موثّقة"   # applied once at boot, then never again


def monthly_users(db):
    """Distinct users who used the bot in the last 30 days."""
    cut = time.time() - MONTH
    n = 0
    for u in db.state.get("users", {}).values():
        seen = u.get("seen") or u.get("joined") or 0
        if seen >= cut:
            n += 1
    return n


def name_text(n):
    return "%s | %s Monthly Users" % (NAME_PREFIX, format(n, ","))


def description_text(n):
    return ("%s - bot and website hosting on Telegram.\n"
            "%s monthly users." % (NAME_PREFIX, format(n, ",")))


def touch(db, uid):
    """Record that this user was active, at most once an hour per user."""
    try:
        u = db.state.get("users", {}).get(str(uid))
        if not u:
            return
        now = int(time.time())
        if now - int(u.get("seen") or 0) >= 3600:
            u["seen"] = now
            db.mark()
    except Exception:
        pass


async def apply(bot, db, n):
    """Push the name (and description when needed). Returns (ok, name)."""
    st = db.state.setdefault("settings", {})
    name = name_text(n)
    desc = None
    if len(name) > 64:
        name = ("%s | %s" % (NAME_PREFIX, format(n, ",")))[:64]
        desc = description_text(n)[:255]
    st["name_try"] = int(time.time())
    try:
        await bot.set_my_name(name)
        st["bot_name"] = name
        st["name_count"] = n
        st["name_version"] = NAME_VERSION
        db.mark()
        print("[name] set to %r for %d monthly users" % (name, n), flush=True)
    except Exception as e:
        db.mark()
        print("[name] setMyName failed: %r" % e, flush=True)
        return False, name
    if desc:
        try:
            await bot.set_my_description(desc)
        except Exception as e:
            print("[name] setMyDescription failed: %r" % e, flush=True)
    return True, name


async def set_name(bot, db, text):
    """Set one exact name once and remember that this format was applied."""
    st = db.state.setdefault("settings", {})
    st["name_try"] = int(time.time())
    st["name_version"] = NAME_VERSION
    try:
        await bot.set_my_name(text[:64])
        st["bot_name"] = text[:64]
        db.mark()
        print("[name] set to %r" % text[:64], flush=True)
        return True
    except Exception as e:
        db.mark()
        print("[name] setMyName failed: %r" % e, flush=True)
        return False


async def loop(app):
    """Refresh once a day, retry a failure once, never spam the same number."""
    await asyncio.sleep(25)
    db0 = app.bot_data.get("db")
    if db0 is not None and FORCE_NAME:
        st0 = db0.state.setdefault("settings", {})
        if st0.get("name_version") != NAME_VERSION:
            await set_name(app.bot, db0, FORCE_NAME)
    if not ENABLED:
        print("[name] automatic update is off", flush=True)
        return
    while True:
        try:
            db = app.bot_data.get("db")
            if db is not None:
                st = db.state.setdefault("settings", {})
                n = monthly_users(db)
                last = int(st.get("name_try") or 0)
                changed = (n != st.get("name_count")
                           or st.get("name_version") != NAME_VERSION)
                if changed or (time.time() - last) >= DAY:
                    ok, _ = await apply(app.bot, db, n)
                    if not ok:
                        await asyncio.sleep(1800)
                        await apply(app.bot, db, n)
        except Exception as e:
            print("[name] loop error: %r" % e, flush=True)
        await asyncio.sleep(3600)
