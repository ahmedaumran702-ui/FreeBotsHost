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

WELCOME_V2 = (
    "أهلاً بك يا {name} في بوت الاستضافة.\n"
    "خطتك الحالية: {plan}\n"
    "رصيدك: {points} نقطة\n\n"
    "عندنا خطتين: خطة مجانية وخطة Pro مدفوعة.\n"
    "من هنا يمكنك أن ترفع ملفات بايثون أو PHP، تفحصها، وتشغّلها وتوقفها في أي وقت من كلمة files.\n"
    "كل رفع ناجح يكلّف 5 نقاط. تستطيع تجميع نقاط من الهدية اليومية ومن دعوة أصدقائك برابطك الخاص."
)

DEFAULT_WELCOME = (
    "أهلاً بك يا {name} في بوت الاستضافة.\n"
    "خطتك الحالية: {plan}\n"
    "رصيدك: {points} نقطة\n\n"
    "عندنا خطتين: خطة مجانية وخطة Pro مدفوعة.\n"
    "من هنا يمكنك أن ترفع ملفات بايثون أو PHP، تفحصها، وتشغّلها وتوقفها في أي وقت من كلمة files.\n"
    "وأيضًا تستطيع أن ترفع موقع جاهز (HTML أو PHP) وتحصل على رابط يعمل من كلمة sites.\n"
    "رفع البوت يكلّف 5 نقاط، ورفع الموقع يكلّف 10 نقاط. تستطيع تجميع نقاط من الهدية اليومية ومن دعوة أصدقائك برابطك الخاص."
)

OLD_WELCOME = (
    "أهلاً {name} \n"
    "رقمك (ID): {id}\n\n"
    "ده بوت استضافة بوتات مجاني: ارفع ملفات بايثون أو PHP وهتشتغل على طول.\n"
    "الخطة المجانية: 3 ملفات، كل ملف حتى 1 ميجا.\n"
    "اختار من القايمة تحت"
)
OLD_GIFT_TEXT = "هدية اليوم: {amount} مكان إضافي للملفات لمدة 24 ساعة"

UPLOAD_COST = 5          # points per successful bot-file upload
SITE_COST = 10           # points per successful website upload
INVITE_REWARD = 5        # points for the inviter on a successful invite
START_POINTS = 50        # starting balance for every new user

DEFAULTS = {
    "welcome": DEFAULT_WELCOME,
    "forced_channels": [],
    "gift_enabled": True,
    "gift_amount": 5,            # points per daily gift
    "gift_text": "هدية اليوم: {amount} نقطة اتضافت لرصيدك",
    "join_notify": True,
    "auto_restart": True,
    "maintenance": False,
    "maintenance_text": "البوت بيتحدث دلوقتي، جرب تاني بعد شوية.",
    "invites_reward": 5,
    "useful_bots": [],           # owner-curated list of bots
    "useful_channels": [],       # owner-curated list of channels
}


class DB:
    def __init__(self):
        self.state = {
            "users": {},
            "admins": [],
            "owner": None,
            "settings": dict(DEFAULTS),
            "sites_counter": 0,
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
        # swap untouched old defaults that still carry emoji
        if self.state["settings"].get("welcome") in (OLD_WELCOME, WELCOME_V2):
            self.state["settings"]["welcome"] = DEFAULT_WELCOME
        if self.state["settings"].get("gift_text") == OLD_GIFT_TEXT:
            self.state["settings"]["gift_text"] = DEFAULTS["gift_text"]
        # migrate old single-running-file state to per-file flags
        for u in self.state["users"].values():
            main = u.pop("main", None)
            was_running = u.pop("running", False)
            u.pop("pro_req", None)
            u.setdefault("points", START_POINTS)
            u.setdefault("site_plan", "free")
            u.setdefault("site_until", 0)
            u.setdefault("site_warned", False)
            for m in u.get("files", []):
                m.setdefault("running", False)
                m.setdefault("token", None)
                m.setdefault("added", u.get("joined", 0))
                if was_running and main and m["name"] == main:
                    m["running"] = True
        # migrate forced channels from plain usernames to dicts
        fixed = []
        for ch in self.state["settings"].get("forced_channels", []):
            if isinstance(ch, dict):
                fixed.append(ch)
            else:
                uname = str(ch).lstrip("@")
                fixed.append({"id": "@" + uname, "title": "@" + uname,
                              "url": "https://t.me/%s" % uname})
        self.state["settings"]["forced_channels"] = fixed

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
                "site_plan": "free", "site_until": 0, "site_warned": False,
                "blocked": False, "refs": 0, "ref_by": ref_by,
                "joined": int(time.time()), "last_gift": 0,
                "points": START_POINTS,
                "files": [],
                "extra_slots": 0, "extra_slots_until": 0,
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
        owner = self.state.get("owner")
        try:
            if owner is not None and int(uid) == int(owner):
                return True
        except (TypeError, ValueError):
            pass
        return int(uid) in config.OWNER_IDS

    def is_admin(self, uid):
        if self.is_owner(uid):
            return True
        for a in self.state.get("admins", []) or []:
            try:
                if int(uid) == int(a):
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def mem_limit(self, uid):
        """Memory a bot of this user may use, in MB, from the plan."""
        try:
            u = self.user(uid)
            if self.is_owner(uid) or (u and self.pro_active(u)):
                return config.MEM_PRO_MB
        except Exception:
            pass
        return config.MEM_FREE_MB

    def run_limit(self, uid):
        """How many bots this user may run at once, from the plan."""
        try:
            u = self.user(uid)
            if self.is_owner(uid) or (u and self.pro_active(u)):
                return config.RUN_PRO_MAX
        except Exception:
            pass
        return config.RUN_FREE_MAX

    def pro_active(self, u):
        """Bot subscription (Python/PHP hosting)."""
        return u.get("plan") == "pro" and u.get("pro_until", 0) > time.time()

    def site_active(self, u):
        """Website-hosting subscription."""
        return (u.get("site_plan") == "pro"
                and u.get("site_until", 0) > time.time())

    def limits(self, u):
        if self.pro_active(u):
            return config.PRO_MAX_FILES, config.PRO_MAX_SIZE
        slots = config.FREE_MAX_FILES
        if u.get("extra_slots_until", 0) > time.time():
            slots += u.get("extra_slots", 0)
        return slots, config.FREE_MAX_SIZE

    def limits_for(self, uid, u):
        """The owner uploads without limits and without points."""
        if self.is_owner(uid):
            return config.OWNER_MAX_FILES, config.OWNER_MAX_BYTES
        return self.limits(u)

    def find_by_username(self, username):
        username = (username or "").lstrip("@").lower()
        for k, u in self.state["users"].items():
            if (u.get("username") or "").lower() == username:
                return int(k), u
        return None, None
