import os

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
PORT = int(os.environ.get("PORT", "10000"))
SETUP_SECRET = os.environ.get("SETUP_SECRET", "")
GH_PAT = os.environ.get("GH_PAT", "")
GH_REPO = os.environ.get("GH_REPO", "")  # owner/repo, state kept on branch "state"
BACKUP_CHAT_ID = int(os.environ.get("BACKUP_CHAT_ID", "0") or 0)
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_IDS", "").split(",") if x.strip().isdigit()}

DATA_DIR = "/tmp/hostbot"
RUN_DIR = os.path.join(DATA_DIR, "run")
USERS_DIR = os.path.join(DATA_DIR, "users")

FREE_MAX_FILES = 3
FREE_MAX_SIZE = 1 * 1024 * 1024        # 1 MB per file
PRO_MAX_FILES = 500
PRO_MAX_SIZE = 20 * 1024 * 1024        # Bot API download limit
MEM_FREE_MB = 120                      # a free bot over this gets a warning
MEM_PRO_MB = 300                       # same for a Pro bot
RUN_FREE_MAX = 3            # bots one free account may run at the same time
RUN_PRO_MAX = 10            # bots one Pro account may run at the same time
MAX_RUNNING = 10                        # concurrent user bots on the free instance
MEM_GUARD_MB = 380                      # refuse new bots when user processes use more than this

# The owner uploads without limits and is never charged points.
OWNER_MAX_FILES = 2000
OWNER_MAX_SITES = 200
OWNER_MAX_BYTES = 20 * 1024 * 1024      # Telegram's own download ceiling

# Website hosting. Static sites go to Cloudflare Pages; PHP sites stay on this
# server. All the numbers below live here so the limits can be changed without
# touching any handler.
CLOUDFLARE_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "")
CLOUDFLARE_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
CF_SELFTEST = os.environ.get("CF_SELFTEST", "") == "1"
SITE_PROJECT_PREFIX = "uh-"

# Site names: the user picks the name, it becomes <slug>.pages.dev, so it has
# to look like a DNS label and must not collide with anything we already own.
# Where PHP sites are served from. Railway sets RAILWAY_PUBLIC_DOMAIN; this is
# the fallback so a link is never relative.
SITE_BASE_URL = (os.environ.get("SITE_BASE_URL", "")
                 or "https://freebotshost-production.up.railway.app")

SITE_SLUG_MIN = 3
SITE_SLUG_MAX = 40
SITE_SLUG_RESERVED = {"uh", "selftest", "www", "api", "admin", "app", "mail",
                      "appstudio-store", "freebotshost", "pages", "cdn"}

# Uploads are accepted automatically once the static scan says they are clean;
# nothing is sent to the owner for approval.

SITE_FREE_MAX = 3                      # static sites per free user
SITE_PRO_MAX = 0                       # 0 = no per-user cap for Pro
SITE_ACCOUNT_GUARD = 90                # stop new sites at this many Pages projects
SITE_FREE_BYTES = 3 * 1024 * 1024
SITE_PRO_BYTES = 20 * 1024 * 1024

# AI inside the chat. Free providers only, and every call is capped per user
# per day so the shared free quota survives.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
AI_MODEL_GEMINI = os.environ.get("AI_MODEL_GEMINI", "gemini-3.1-flash-lite")
AI_MODEL_GROQ = os.environ.get("AI_MODEL_GROQ", "openai/gpt-oss-120b")
AI_DAILY_FREE = 30                     # messages per free user per day
AI_DAILY_PRO = 100                     # per Pro user per day
AI_DAILY_GLOBAL = 400                  # whole bot per day
AI_MAX_TOKENS = 1500                   # output cap per reply
AI_TIMEOUT = 90                        # seconds per provider call
AI_MAX_FILE = 2 * 1024 * 1024         # hard cap for the AI file tools
AI_CHUNK = 24 * 1024                   # size of one analysed piece
AI_FIX_CHUNK = 12 * 1024                # smaller piece when rewriting code
AI_FIX_MAX = 320 * 1024                 # biggest file the fixer will rewrite
AI_CHUNK_MAX = 60                      # pieces we will analyse in one go

# --- website login ---
LOGIN_BOT_TOKEN = os.environ.get("LOGIN_BOT_TOKEN", "")
LOGIN_BOT_USERNAME = os.environ.get("LOGIN_BOT_USERNAME", "UltraHostLoginBot")
SITE_URL = os.environ.get("SITE_URL",
                          "https://ultrahost-1jt.pages.dev")
SITE_PUBLIC_URL = os.environ.get("SITE_PUBLIC_URL", SITE_URL)
LOGIN_REQUIRED = os.environ.get("LOGIN_REQUIRED", "0") == "1"

LANGS = {"py": "python", "php": "php"}
LANG_LABEL = {"python": "بايثون", "php": "PHP"}
