"""Free AI for the hosting bot: chat, file check, file fix, bot writing.

Everything here runs on models that need no API key and no card. The keyless
providers are tried first; Gemini and Groq (keys in the environment) are the
last resort, and only when their keys exist.

On top of the models sits a small agent layer. Each agent has one job and its
own model order, so a code fix starts on a coder model and a summary starts on
a fast one. If a model errors, times out or comes back blank, the next model in
the chain takes over and the user sees nothing. Every failure is counted so the
owner can see which models are actually alive.
"""
import re
import time

import aiohttp

import config

NEXUS_URL = "https://nexus-gateway.schoolofmindlight.workers.dev/chat"
POLL_URL = "https://text.pollinations.ai/openai"
BOKA_URL = "https://bokachda.duckdns.org/ask-ai"

GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "%s:generateContent")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

BASE_SYSTEM = ("أنت مساعد برمجي داخل بوت استضافة تليجرام. "
               "أجب بالعربية الفصحى البسيطة، والكود بالإنجليزية. "
               "إذا طُلب منك كود، فأعد الملف كاملًا داخل ``` في كتلة واحدة، "
               "دون أي شرح داخل الكتلة. "
               "لا تقل أبدًا إنك لا تستطيع إرسال ملفات أو مرفقات: أنت لا ترسل "
               "شيئًا بنفسك، البوت هو الذي يلفّ الكود في ملف ZIP ويرسله. "
               "مهمتك أن تعيد الكود كاملًا في ردك، وهذا كل المطلوب.")

SYSTEM = BASE_SYSTEM

# The keyless models, exactly as they are offered today.
NEXUS_MODELS = [
    "openai/gpt-5-mini",
    "deepseek/deepseek-chat",
    "google/gemini-2.5-flash-lite",
    "qwen/qwen-coder-32b",
    "qwen/qwen3-32b",
    "storyteller/story_muse",
    "storyteller/novel_crafter",
    "storyteller/roleplay",
    "wealth/starter",
    "tourism/trip_scout",
    "relationship/luna",
    "destiny/default",
]

# provider -> model id, used by the chains below.
N = "nexus"
P = "pollinations"
B = "bokachda"
G = "gemini"
Q = "groq"


class AIError(Exception):
    pass


# ---------------------------------------------------------------- stats

STATS = {"ok": {}, "fail": {}, "last": {}}


def _count(bucket, key):
    STATS[bucket][key] = STATS[bucket].get(key, 0) + 1


def _record(model, ok, why=""):
    _count("ok" if ok else "fail", model)
    if not ok:
        STATS["last"][model] = why[:160]
        print("[ai] %s failed: %s" % (model, why[:200]), flush=True)


def _persist(db):
    if db is None:
        return
    try:
        db.state.setdefault("settings", {})["ai_stats"] = {
            "ok": dict(STATS["ok"]),
            "fail": dict(STATS["fail"]),
            "last": dict(STATS["last"]),
        }
    except Exception:
        pass


def stats():
    return {"ok": dict(STATS["ok"]), "fail": dict(STATS["fail"])}


def working_models():
    """Keyless models that have answered at least once and not always failed."""
    out = []
    for name in NEXUS_MODELS + ["openai"]:
        ok = STATS["ok"].get(name, 0)
        bad = STATS["fail"].get(name, 0)
        if ok and ok >= bad:
            out.append(name)
    return out


# ---------------------------------------------------------------- helpers

_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def _clean(text):
    """Drop a model's reasoning block and any leftover think tag."""
    t = (text or "").strip()
    if not t:
        return ""
    t = _THINK.sub("", t)
    low = t.lower()
    if "<think>" in low:
        # Unterminated reasoning: keep only what came after the last close.
        idx = low.rfind("</think>")
        t = t[idx + len("</think>"):] if idx >= 0 else ""
    t = t.strip()
    for tag in ("<|end|>", "<|endoftext|>"):
        t = t.replace(tag, "")
    return t.strip()


def _flat(messages, system):
    """One text prompt for the providers that take a single string."""
    parts = []
    if system:
        parts.append(system)
    for m in messages or []:
        role = "المستخدم" if m.get("role") == "user" else "المساعد"
        parts.append("%s: %s" % (role, (m.get("content") or "").strip()))
    parts.append("المساعد:")
    return "\n\n".join(parts)


def _session(timeout):
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout),
        headers={"User-Agent": "Mozilla/5.0"})


async def _json_post(url, body, timeout, headers=None):
    async with _session(timeout) as s:
        async with s.post(url, json=body, headers=headers or {}) as r:
            status = r.status
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = None
            if status != 200:
                raise AIError("http %s" % status)
            if not isinstance(data, dict):
                raise AIError("bad json")
            return data


# ---------------------------------------------------------------- providers

async def _nexus(model, messages, system, max_tokens, timeout):
    data = await _json_post(NEXUS_URL, {"model": model,
                                        "text": _flat(messages, system)},
                            timeout)
    text = _clean(data.get("response") or data.get("text") or "")
    if not text:
        raise AIError("empty")
    return text


async def _pollinations(model, messages, system, max_tokens, timeout):
    msgs = list(messages or [])
    if system:
        msgs = [{"role": "system", "content": system}] + msgs
    data = await _json_post(POLL_URL, {"model": model or "openai",
                                       "messages": msgs}, timeout)
    try:
        text = _clean(data["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError):
        raise AIError("empty")
    if not text:
        raise AIError("empty")
    return text


async def _bokachda(model, messages, system, max_tokens, timeout):
    data = await _json_post(BOKA_URL, {"question": _flat(messages, system)},
                            timeout)
    text = _clean(data.get("response") or "")
    if not text:
        raise AIError("empty")
    return text


async def _gemini(model, messages, system, max_tokens, timeout):
    if not config.GEMINI_API_KEY:
        raise AIError("no key")
    contents = []
    for m in messages:
        role = "user" if m.get("role") == "user" else "model"
        contents.append({"role": role,
                         "parts": [{"text": m.get("content", "")}]})
    body = {"contents": contents,
            "generationConfig": {"maxOutputTokens": max_tokens,
                                 "temperature": 0.35}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    url = GEMINI_URL % (model or config.AI_MODEL_GEMINI)
    async with _session(timeout) as s:
        async with s.post(url, params={"key": config.GEMINI_API_KEY},
                          json=body) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise AIError("http %s" % r.status)
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        raise AIError("empty")
    text = _clean("".join(p.get("text", "") for p in parts))
    if not text:
        raise AIError("empty")
    return text


async def _groq(model, messages, system, max_tokens, timeout):
    if not config.GROQ_API_KEY:
        raise AIError("no key")
    msgs = list(messages)
    if system:
        msgs = [{"role": "system", "content": system}] + msgs
    headers = {"Authorization": "Bearer %s" % config.GROQ_API_KEY}
    body = {"model": model or config.AI_MODEL_GROQ, "messages": msgs,
            "max_tokens": max_tokens, "temperature": 0.35}
    data = await _json_post(GROQ_URL, body, timeout, headers)
    try:
        text = _clean(data["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        raise AIError("empty")
    if not text:
        raise AIError("empty")
    return text


CALLS = {N: _nexus, P: _pollinations, B: _bokachda, G: _gemini, Q: _groq}


# ---------------------------------------------------------------- agents

def _chain(*pairs):
    return [(prov, model) for prov, model in pairs]


AGENTS = {
    "general": {
        "label": "عام",
        "system": BASE_SYSTEM,
        "max_tokens": config.AI_MAX_TOKENS,
        "chain": _chain((N, "openai/gpt-5-mini"),
                        (N, "google/gemini-2.5-flash-lite"),
                        (N, "deepseek/deepseek-chat"),
                        (P, "openai"),
                        (N, "qwen/qwen3-32b"),
                        (B, "gemini_3_7"),
                        (G, config.AI_MODEL_GEMINI),
                        (Q, config.AI_MODEL_GROQ)),
    },
    "explain": {
        "label": "شرح",
        "system": BASE_SYSTEM + " مهمتك الشرح: فكّك الكود أو الفكرة خطوة خطوة "
                                "بالعربي، دون ما ترجع كود جديد إلا لو اتطلب.",
        "max_tokens": config.AI_MAX_TOKENS,
        "chain": _chain((N, "openai/gpt-5-mini"),
                        (N, "deepseek/deepseek-chat"),
                        (N, "google/gemini-2.5-flash-lite"),
                        (P, "openai"),
                        (B, "gemini_3_7"),
                        (G, config.AI_MODEL_GEMINI),
                        (Q, config.AI_MODEL_GROQ)),
    },
    "fix": {
        "label": "تصليح",
        "system": BASE_SYSTEM + " مهمتك التصليح: ترجّع الملف كامل سليم بعد "
                                "التعديل، مش جزء ناقص، وجوه بلوك واحد.",
        "max_tokens": config.AI_MAX_TOKENS,
        "chain": _chain((N, "deepseek/deepseek-chat"),
                        (N, "openai/gpt-5-mini"),
                        (N, "google/gemini-2.5-flash-lite"),
                        (N, "qwen/qwen-coder-32b"),
                        (P, "openai"),
                        (N, "qwen/qwen3-32b"),
                        (G, config.AI_MODEL_GEMINI),
                        (Q, config.AI_MODEL_GROQ)),
    },
    "bot": {
        "label": "كتابة بوت",
        "long": True,
        "system": BASE_SYSTEM + " مهمتك كتابة بوت تليجرام كامل ويعمل: ملف "
                                "واحد، متوافق مع python-telegram-bot 21، "
                                "ودون أي مكتبة محتاجة مفتاح أو فلوس.",
        "max_tokens": config.AI_MAX_TOKENS * 4,
        "chain": _chain((N, "openai/gpt-5-mini"),
                        (N, "deepseek/deepseek-chat"),
                        (N, "qwen/qwen-coder-32b"),
                        (N, "google/gemini-2.5-flash-lite"),
                        (P, "openai"),
                        (N, "qwen/qwen3-32b"),
                        (G, config.AI_MODEL_GEMINI),
                        (Q, config.AI_MODEL_GROQ)),
    },
    "summary": {
        "label": "ملخص",
        "system": BASE_SYSTEM + " مهمتك التلخيص: أقصر ملخص مفيد، نقاط قصيرة.",
        "max_tokens": min(config.AI_MAX_TOKENS, 900),
        "chain": _chain((N, "google/gemini-2.5-flash-lite"),
                        (N, "openai/gpt-5-mini"),
                        (N, "qwen/qwen3-32b"),
                        (P, "openai"),
                        (N, "deepseek/deepseek-chat"),
                        (G, config.AI_MODEL_GEMINI),
                        (Q, config.AI_MODEL_GROQ)),
    },
}

FIX_WORDS = ("صلح", "إصلاح", "اصلاح", "تصليح", "fix", "خطأ", "غلط",
             "مش يعمل", "مش بيشتغل", "error", "باگ", "bug")
BOT_WORDS = ("اكتب بوت", "اكتب لي بوت", "بوت جديد", "اعمل بوت", "برمج بوت",
             "bot", "كود بوت")
EXPLAIN_WORDS = ("اشرح", "اشرحلي", "شرح", "إيه معنى", "ايه معنى", "يعني إيه",
                 "explain", "فهمني")
SUMMARY_WORDS = ("لخص", "تلخيص", "ملخص", "summary", "summarize")


REFUSALS = ("لا يمكنني إرسال", "لا أستطيع إرسال", "لا يمكنني إرسال ملف",
            "لا أستطيع إرسال ملف", "cannot send files", "can't send files",
            "لا يمكنني تقديم ملفات", "لا أستطيع إنشاء ملفات")


def looks_refusal(text):
    """True when the model answered with 'I cannot send files' instead of code."""
    t = (text or "").strip()
    if not t:
        return False
    for phrase in REFUSALS:
        if phrase in t:
            return True
    return False


PLACEHOLDERS = ("هنا يتم", "يتم إكمال", "بقية الأحاديث", "وهكذا حتى",
                "أكمل بقية", "تكملة", "...", "…", "[...]")


def looks_placeholder(text):
    """True when the model left a gap instead of the real content."""
    t = (text or "")
    for phrase in PLACEHOLDERS:
        if phrase in t:
            return True
    return False


def pick_agent(text):
    """The agent whose job matches what the user asked for."""
    t = (text or "").lower()
    for words, name in ((BOT_WORDS, "bot"), (FIX_WORDS, "fix"),
                        (SUMMARY_WORDS, "summary"),
                        (EXPLAIN_WORDS, "explain")):
        for w in words:
            if w in t:
                return name
    return "general"


def enabled():
    """Keyless models are always available; keys only add the last resort."""
    return True


async def ask(messages, agent="general", system=None, max_tokens=None, db=None):
    """One reply from the agent's model chain. Raises AIError if all fail."""
    spec = AGENTS.get(agent) or AGENTS["general"]
    budget = max_tokens or spec["max_tokens"]
    sys_text = system or spec["system"]
    last = ""
    for prov, model in spec["chain"]:
        fn = CALLS.get(prov)
        if not fn:
            continue
        if prov in (G, Q) and not (config.GEMINI_API_KEY if prov == G
                                   else config.GROQ_API_KEY):
            continue
        label = model if prov in (N, P, B) else "%s:%s" % (prov, model)
        timeout = config.AI_TIMEOUT
        if prov == B:
            timeout = max(timeout, 75)
        try:
            text = await fn(model, messages, sys_text, budget, timeout)
        except Exception as e:
            last = "%s %r" % (label, e)
            _record(label, False, repr(e))
            continue
        _record(label, True)
        _persist(db)
        return text
    _persist(db)
    raise AIError(last or "all models failed")


# ---------------------------------------------------------------- quota

def _today():
    return time.strftime("%Y-%m-%d")


def quota(db, uid, u):
    """(allowed, used, limit) for this user today, rolling the counters over."""
    st = db.state.setdefault("settings", {})
    day = _today()
    if st.get("ai_day") != day:
        st["ai_day"] = day
        st["ai_global"] = 0
    a = u.setdefault("ai", {"day": day, "used": 0})
    if a.get("day") != day:
        a["day"] = day
        a["used"] = 0
    try:
        limit = (config.AI_DAILY_PRO if db.pro_active(u)
                 else config.AI_DAILY_FREE)
        if db.is_admin(uid):
            limit = config.AI_DAILY_PRO
    except Exception:
        limit = config.AI_DAILY_FREE
    used = int(a.get("used") or 0)
    global_used = int(st.get("ai_global") or 0)
    return (used < limit and global_used < config.AI_DAILY_GLOBAL), used, limit


def consume(db, uid, u):
    st = db.state.setdefault("settings", {})
    a = u.setdefault("ai", {"day": _today(), "used": 0})
    a["used"] = int(a.get("used") or 0) + 1
    st["ai_global"] = int(st.get("ai_global") or 0) + 1
    db.mark()


def history(u):
    return u.setdefault("ai", {}).setdefault("hist", [])


def reset_history(u):
    u.setdefault("ai", {})["hist"] = []


def split_chunks(code, size):
    """Cut a file into pieces near function/class boundaries."""
    lines = (code or "").splitlines(keepends=True)
    parts, cur, cur_len = [], [], 0
    for line in lines:
        starts_block = (line[:1] not in (" ", "\t")
                        and (line.startswith(("def ", "class ", "@"))
                             or line.startswith(("async def ",))))
        if cur and cur_len + len(line) > size and (
                starts_block or cur_len > size * 1.4):
            parts.append("".join(cur))
            cur, cur_len = [], 0
        cur.append(line)
        cur_len += len(line)
    if cur:
        parts.append("".join(cur))
    return parts or [code or ""]


def code_block(text):
    """The longest fenced block in a reply, or the whole reply."""
    blocks = re.findall(r"```(?:[A-Za-z0-9_+-]*)\n(.*?)```", text or "", re.S)
    if not blocks:
        return (text or "").strip()
    return max(blocks, key=len).strip()
