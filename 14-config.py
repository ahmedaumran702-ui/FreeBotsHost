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

SITE_FREE_MAX = 3                      # static sites per free user
SITE_PRO_MAX = 0                       # 0 = no per-user cap for Pro
SITE_ACCOUNT_GUARD = 90                # stop new sites at this many Pages projects
SITE_FREE_BYTES = 3 * 1024 * 1024
SITE_PRO_BYTES = 20 * 1024 * 1024

LANGS = {"py": "python", "php": "php"}
LANG_LABEL = {"python": "بايثون", "php": "PHP"}
