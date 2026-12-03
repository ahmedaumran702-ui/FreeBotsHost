"""State: JSON in memory, persisted as a pinned document in a Telegram chat.

The backup chat is BACKUP_CHAT_ID (owner's DM with the bot). On every save the bot
sends state.json there silently, pins the newest copy and deletes the previous one.
On boot it restores from the pinned message. No external service needed.
"""
import io
import json
import threading
import time

import config

DEFAULT_WELCOME = (
    "أهلاً {name} 👋\n"
    "رقمك (ID): {id}\n\n"
    "ده بوت استضافة بوتات مجاني: ارفع ملفات بايثون أو PHP وهتشتغل على طول.\n"
    "الخطة المجانية: 10 ملفات، كل ملف حتى 1 ميجا.\n"
    "اختار من القايمة تحت 👇"
)

DEFAULTS = {
    "welcome": DEFAULT_WELCOME,
    "forced_channels": [],
    "gift_enabled": True,
    "gift_type": "slots",       # slots | pro_hours
    "gift_amount": 2,
    "gift_text": "هدية اليوم: {amount} مكان إضافي للملفات لمدة 24 ساعة 🎁",
    "join_notify": True,
    "maintenance": False,
    "invites_reward": 5,
}


class DB:
    def __init__(self):
        self.state = {
            "users": {},
            "admins": [],
            "owner": None,
            "settings": dict(DEFAULTS),
            "bot_username": "",
        }
        self.dirty = False
        self.last_save = 0.0
        self.lock = threading.Lock()
        self.bot = None
        self._pinned_id = None

    def set_bot(self, bot):
        self.bot = bot

    def _apply(self, st):
        self.state.update(st)
        self.state["settings"] = {**DEFAULTS, **st.get("settings", {})}

    async def load(self):
        chat_id = config.BACKUP_CHAT_ID
        if not (self.bot and chat_id):
            print("[db] no backup chat configured, starting fresh", flush=True)
            return
        try:
            chat = await self.bot.get_chat(chat_id)
            pm = getattr(chat, "pinned_message", None)
            if pm and pm.document:
                f = await pm.document.get_file()
                raw = bytes(await f.download_as_bytearray()).decode()
                self._apply(json.loads(raw))
                self._pinned_id = pm.message_id
                print("[db] restored %d users from pinned backup"
                      % len(self.state["users"]), flush=True)
            else:
                print("[db] no pinned backup yet", flush=True)
        except Exception as e:
            print("[db] load failed: %r" % e, flush=True)

    def mark(self):
        with self.lock:
            self.dirty = True

    async def save(self, force=False):
        with self.lock:
            if not self.dirty and not force:
                return
            if not (self.bot and (config.BACKUP_CHAT_ID or self.state.get("owner"))):
                return
            if not force and time.time() - self.last_save < 15:
                return
            payload = json.dumps(self.state, ensure_ascii=False, indent=1).encode()
        chat_id = config.BACKUP_CHAT_ID or self.state["owner"]
        try:
            msg = await self.bot.send_document(
                chat_id, document=io.BytesIO(payload), filename="state.json",
                disable_notification=True)
            try:
                await self.bot.pin_chat_message(chat_id, msg.message_id,
                                                disable_notification=True)
            except Exception as e:
                print("[db] pin failed: %r" % e, flush=True)
            if self._pinned_id and self._pinned_id != msg.message_id:
                try:
                    await self.bot.unpin_chat_message(chat_id, self._pinned_id)
                    await self.bot.delete_message(chat_id, self._pinned_id)
                except Exception:
                    pass
            self._pinned_id = msg.message_id
            with self.lock:
                self.dirty = False
                self.last_save = time.time()
            print("[db] state saved to telegram backup", flush=True)
        except Exception as e:
            print("[db] save failed: %r" % e, flush=True)

    # --- helpers ---
    def user(self, uid):
        return self.state["users"].get(str(uid))

    def ensure_user(self, uid, name, username, ref_by=None):
        key = str(uid)
        u = self.state["users"].get(key)
        is_new = u is None
        if is_new:
            u = {
                "name": name or "", "username": username or "",
                "plan": "free", "pro_lang": None, "pro_until": 0,
                "blocked": False, "refs": 0, "ref_by": ref_by,
                "joined": int(time.time()), "last_gift": 0,
                "files": [], "main": None, "running": False,
                "extra_slots": 0, "extra_slots_until": 0,
                "pro_req": None,
            }
            self.state["users"][key] = u
            if ref_by and str(ref_by) in self.state["users"] and str(ref_by) != key:
                self.state["users"][str(ref_by)]["refs"] += 1
        else:
            u["name"] = name or u["name"]
            u["username"] = username or u.get("username", "")
        self.mark()
        return u, is_new

    def is_owner(self, uid):
        return uid == self.state.get("owner") or uid in config.OWNER_IDS

    def is_admin(self, uid):
        return self.is_owner(uid) or uid in self.state.get("admins", [])

    def pro_active(self, u):
        return u.get("plan") == "pro" and u.get("pro_until", 0) > time.time()

    def limits(self, u):
        if self.pro_active(u):
            return config.PRO_MAX_FILES, config.PRO_MAX_SIZE
        slots = config.FREE_MAX_FILES
        if u.get("extra_slots_until", 0) > time.time():
            slots += u.get("extra_slots", 0)
        return slots, config.FREE_MAX_SIZE

    def find_by_username(self, username):
        username = (username or "").lstrip("@").lower()
        for k, u in self.state["users"].items():
            if (u.get("username") or "").lower() == username:
                return int(k), u
        return None, None
