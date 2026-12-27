"""One-off owner request: list every hosted user bot, keep only the news bot.

The owner asked for every user bot to be stopped and removed except the news
bot (insight_news). This module runs once at boot, sends the list to the owner
first, then removes what is not the keeper. Everything is also exposed on
/report/<TOKEN> so the result can be read without the host's dashboard.

Set PHASE to "" to switch it off completely.
"""
import os
import time

import config
import util

PHASE = "delete"               # "list" = report only, "delete" = stop and remove
TOKEN = "e80bf175ee6dae85b7c7"            # random path, unguessable
KEEP_MATCH = "insight_news"    # the only bot that stays
# Held back on purpose: the account shares the owner's display name but is not
# the owner account. The parent is checking whether it is his second account.
EXCLUDE_UIDS = {"8988809386"}

LAST = {"phase": PHASE, "started": None, "listed": [], "deleted": [],
        "kept": [], "errors": [], "done": False}


def _owner(db):
    return config.BACKUP_CHAT_ID or db.state.get("owner")


def _row(u, uid, f):
    uname = (u.get("username") or "").strip()
    return {"uid": str(uid),
            "user": u.get("name") or "بدون اسم",
            "username": ("@" + uname) if uname else "",
            "bot": f.get("name") or "?",
            "lang": f.get("lang") or "?",
            "running": bool(f.get("running"))}


def _is_keeper(f):
    return KEEP_MATCH in (f.get("name") or "").lower()


def _is_admin_user(db, uid):
    try:
        iuid = int(uid)
    except (TypeError, ValueError):
        return True
    try:
        return bool(db.is_owner(iuid) or db.is_admin(iuid))
    except Exception:
        return True


def _describe(rows):
    lines = []
    for r in rows:
        who = r["user"] + (" " + r["username"] if r["username"] else "")
        lines.append("- {bot} | {who} | {uid}{run}".format(
            bot=r["bot"], who=who, uid=r["uid"],
            run=" (شغال)" if r["running"] else ""))
    return "\n".join(lines)


async def run(app):
    db = app.bot_data["db"]
    runner = app.bot_data["runner"]
    LAST["started"] = time.time()
    listed, kept, deleted, errors = [], [], [], []
    for uid_s, u in list(db.state.get("users", {}).items()):
        files = list(u.get("files", []))
        if not files:
            continue
        admin_user = _is_admin_user(db, uid_s)
        for f in files:
            row = _row(u, uid_s, f)
            if admin_user or _is_keeper(f) or str(uid_s) in EXCLUDE_UIDS:
                row["why"] = ("admin" if admin_user else
                              "held" if str(uid_s) in EXCLUDE_UIDS else "keeper")
                kept.append(row)
            else:
                listed.append(row)
    LAST["listed"] = listed
    LAST["kept"] = kept
    print("[cleanup] phase={0} listed={1} kept={2}".format(
        PHASE, len(listed), len(kept)), flush=True)

    owner = _owner(db)
    if owner:
        head = ("تنظيف بوتات المستخدمين ({0})\n\nهيتمسح ({1}):\n{2}\n\n"
                "هيفضل ({3}):\n{4}").format(
                    "مسح فعلي" if PHASE == "delete" else "قائمة فقط",
                    len(listed), _describe(listed) or "مفيش",
                    len(kept), _describe(kept) or "مفيش")
        try:
            await app.bot.send_message(owner, head[:4000])
        except Exception as e:
            print("[cleanup] notify failed: {0!r}".format(e), flush=True)

    if PHASE == "delete":
        for row in listed:
            uid = int(row["uid"])
            name = row["bot"]
            u = db.state["users"].get(str(uid))
            if not u:
                continue
            try:
                if runner.is_running(uid, name):
                    await runner.stop(uid, name)
            except Exception as e:
                errors.append("stop {0}: {1!r}".format(name, e))
            u["files"] = [f for f in u.get("files", [])
                          if (f.get("name") or "") != name]
            for p in (os.path.join(util.user_dir(uid), name),
                      runner.log_path(uid, name)):
                try:
                    os.remove(p)
                except OSError:
                    pass
            deleted.append(row)
        db.mark()
        try:
            await db.save(force=True)
        except Exception as e:
            errors.append("save: {0!r}".format(e))
        LAST["deleted"] = deleted
        LAST["errors"] = errors
        if owner:
            try:
                await app.bot.send_message(
                    owner,
                    "خلص المسح.\nاتمسح: {0}\nفضل: {1}\nأخطاء: {2}".format(
                        len(deleted), len(kept), len(errors))[:4000])
            except Exception as e:
                print("[cleanup] summary failed: {0!r}".format(e), flush=True)
    LAST["done"] = True
    print("[cleanup] done deleted={0} kept={1} errors={2}".format(
        len(LAST["deleted"]), len(kept), len(LAST["errors"])), flush=True)
