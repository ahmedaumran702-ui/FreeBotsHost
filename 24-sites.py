"""Website hosting for users.

Static sites are served directly by the bot's own aiohttp web server under a
secret per-user path:  <host>/s/<uid>/<secret>/...
PHP sites run behind PHP's built-in server on a private local port and are
proxied through the same secret path, so both kinds share one public URL shape.

Everything lives in /tmp (ephemeral on the free host), so each uploaded site
zip is backed up to the Telegram backup chat and restored on boot.
"""
import asyncio
import os
import re
import secrets
import shutil
import time
import zipfile

from aiohttp import web

import config

SECRET_RE = re.compile(r"^[a-f0-9]{24}$")


def sites_root():
    return os.path.join(config.DATA_DIR, "sites")


def user_site_dir(uid, sid):
    return os.path.join(sites_root(), str(uid), str(sid))


def limits(pro, owner=False):
    """(max sites, max bytes). A max of 0 means no per-user cap."""
    if owner:
        return config.OWNER_MAX_SITES, config.OWNER_MAX_BYTES
    if pro:
        return config.SITE_PRO_MAX, config.SITE_PRO_BYTES
    return config.SITE_FREE_MAX, config.SITE_FREE_BYTES


def validate_upload(u, is_pro, size, owner=False):
    max_sites, max_bytes = limits(is_pro, owner)
    if max_sites and len(u.get("sites", [])) >= max_sites:
        return False, ("وصلت للحد الأقصى (%d موقع). امسح موقع أو اشترك في Pro."
                       % max_sites)
    if size and size > max_bytes:
        return False, ("حجم الموقع أكبر من المسموح (%d ميجا)."
                       % (max_bytes // 1048576))
    return True, ""


def _extract(zip_path, dest, max_bytes=None):
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        total = 0
        for n in names:
            parts = n.split("/")
            if n.startswith("/") or ".." in parts or ":" in parts[0]:
                raise ValueError("bad path in zip")
            total += z.getinfo(n).file_size
        if max_bytes and total > max_bytes:
            raise ValueError("المحتوى بعد فك الضغط أكبر من المسموح (%d ميجا)"
                             % (max_bytes // 1048576))
        z.extractall(dest)
    entries = os.listdir(dest)
    if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
        inner = os.path.join(dest, entries[0])
        for e in os.listdir(inner):
            shutil.move(os.path.join(inner, e), os.path.join(dest, e))
        os.rmdir(inner)
    return names


def install_site(state, u, uid, zip_path, display_name, size, max_bytes=None,
                 slug=None):
    """Unpack an uploaded site zip into its own folder. Returns the site dict."""
    state["sites_counter"] = int(state.get("sites_counter", 0)) + 1
    sid = str(state["sites_counter"])
    dest = user_site_dir(uid, sid)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(dest, exist_ok=True)
    names = _extract(zip_path, dest, max_bytes)
    kind = "php" if any(n.lower().endswith(".php") for n in names) else "static"
    site = {
        "id": sid,
        "name": (display_name or "موقع")[:40],
        "secret": secrets.token_hex(12),
        "slug": slug or "",
        "kind": kind,
        "size": int(size or 0),
        "created": int(time.time()),
        "zip_file_id": None,
    }
    u.setdefault("sites", []).append(site)
    return site


def install_html(state, u, uid, html_path, display_name, size, slug=None):
    """A single .html upload becomes a one-page site."""
    state["sites_counter"] = int(state.get("sites_counter", 0)) + 1
    sid = str(state["sites_counter"])
    dest = user_site_dir(uid, sid)
    os.makedirs(dest, exist_ok=True)
    shutil.copyfile(html_path, os.path.join(dest, "index.html"))
    site = {
        "id": sid,
        "name": (display_name or "موقع")[:40],
        "secret": secrets.token_hex(12),
        "slug": slug or "",
        "kind": "static",
        "size": int(size or 0),
        "created": int(time.time()),
        "zip_file_id": None,
    }
    u.setdefault("sites", []).append(site)
    return site


def restore_site(state, u, uid, site, zip_path):
    """Re-unpack a backed-up site zip after a restart."""
    dest = user_site_dir(uid, site["id"])
    if os.path.isdir(dest):
        return True
    os.makedirs(dest, exist_ok=True)
    try:
        _extract(zip_path, dest)
        return True
    except Exception:
        return False


def has_index(uid, site):
    """A site only opens if it has something to serve at the root."""
    dest = user_site_dir(uid, site["id"])
    for name in ("index.html", "index.htm", "index.php"):
        if os.path.isfile(os.path.join(dest, name)):
            return True
    return False


def find_site(state, uid, secret):
    u = state["users"].get(str(uid))
    if not u:
        return None
    for s in u.get("sites", []):
        if s.get("secret") == secret:
            return s
    return None


def find_site_by_slug(state, slug):
    """Every site with this slug, across all users (slugs are unique)."""
    slug = (slug or "").strip().lower()
    if not slug:
        return None, None
    for uid_s, u in state.get("users", {}).items():
        for s in u.get("sites", []):
            if (s.get("slug") or "").lower() == slug:
                return uid_s, s
    return None, None


def public_url(uid, site):
    """Cloudflare sites carry their own public link; PHP sites stay on this host."""
    if site.get("url"):
        return site["url"]
    base = (os.environ.get("RENDER_EXTERNAL_URL", "")
            or os.environ.get("PUBLIC_URL", "")
            or (("https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"])
                if os.environ.get("RAILWAY_PUBLIC_DOMAIN") else "")
            or config.SITE_BASE_URL).rstrip("/")
    if site.get("slug"):
        return "%s/w/%s/" % (base, site["slug"])
    return "%s/s/%s/%s/" % (base, uid, site["secret"])


def remove_site(u, uid, sid):
    for s in list(u.get("sites", [])):
        if s["id"] == sid:
            u["sites"].remove(s)
            dest = user_site_dir(uid, sid)
            if os.path.isdir(dest):
                shutil.rmtree(dest, ignore_errors=True)
            return s
    return None


def _own_tree(dest, uid):
    """Give a site's files to the uid that will run them (never via symlinks)."""
    try:
        import runner as _r
        n = _r._alloc_num(uid)
    except Exception:
        return
    try:
        os.lchown(dest, n, n)
        os.chmod(dest, 0o700)
    except OSError:
        pass
    for root, _dirs, files in os.walk(dest):
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                if os.path.islink(fp):
                    os.lchown(fp, n, n)
                else:
                    os.chown(fp, n, n, follow_symlinks=False)
                    os.chmod(fp, 0o600)
            except OSError:
                pass


class PhpSites:
    """Keeps one PHP built-in server running per PHP site, started on demand."""

    def __init__(self):
        self.procs = {}

    def port(self, uid, sid):
        return 8900 + (abs(hash("%s|%s" % (uid, sid))) % 400)

    async def ensure(self, uid, site):
        key = "%s|%s" % (uid, site["id"])
        p = self.procs.get(key)
        port = self.port(uid, site["id"])
        if p and p.returncode is None:
            return port
        dest = user_site_dir(uid, site["id"])
        if not os.path.isdir(dest):
            return None
        _own_tree(dest, uid)
        log_path = os.path.join(config.DATA_DIR, "site-%s-%s.log" % (uid, site["id"]))
        log = open(log_path, "ab", buffering=0)
        try:
            import runner as _runner
            # C1: a user's PHP site is user code. It runs as that user's own
            # uid with a scrubbed environment (no bot token, no API keys, no
            # DATABASE_URL) and the same memory/process limits as a bot.
            _n = _runner._alloc_num(uid)
            _env = {"PATH": "/usr/local/bin:/usr/bin:/bin",
                    "HOME": dest, "TMPDIR": dest,
                    "PHP_CLI_SERVER_WORKERS": "2"}
            p = await asyncio.create_subprocess_exec(
                "php", "-S", "127.0.0.1:%d" % port, "-t", dest,
                env=_env, preexec_fn=_runner._limits_for(uid, 256),
                stdout=log, stderr=asyncio.subprocess.STDOUT, cwd=dest)
        except Exception as e:
            print("[sites] php start failed: %r" % e, flush=True)
            return None
        self.procs[key] = p
        await asyncio.sleep(1)
        if p.returncode is not None:
            return None
        return port

    def stop(self, uid, sid):
        key = "%s|%s" % (uid, sid)
        p = self.procs.pop(key, None)
        if p and p.returncode is None:
            try:
                p.kill()
            except Exception:
                pass


async def serve(request, state, php_sites):
    """Serve one request for a user site, by slug (/w/<slug>/) or by the old
    uid/secret link so links handed out before slugs keep working."""
    mi = request.match_info
    tail = mi.get("tail") or ""
    if mi.get("slug"):
        uid, site = find_site_by_slug(state, mi["slug"])
    else:
        uid = mi["uid"]
        site = find_site(state, uid, mi["secret"])
    if not site:
        return web.Response(status=404, text="not found")
    dest = user_site_dir(uid, site["id"])
    if not os.path.isdir(dest):
        return web.Response(status=404, text="site is being restored")
    if site.get("kind") == "php":
        port = await php_sites.ensure(uid, site)
        if not port:
            return web.Response(status=503, text="site starting, try again")
        import aiohttp
        url = "http://127.0.0.1:%d/%s" % (port, tail)
        if request.query_string:
            url += "?" + request.query_string
        body = await request.read()
        headers = {}
        for k, v in request.headers.items():
            if k.lower() in ("host", "content-length", "connection",
                             "accept-encoding"):
                continue
            headers[k] = v
        try:
            async with aiohttp.ClientSession() as s:
                async with s.request(request.method, url, data=body or None,
                                     headers=headers,
                                     timeout=aiohttp.ClientTimeout(total=25)) as r:
                    out = await r.read()
                    resp = web.Response(status=r.status, body=out)
                    for k, v in r.headers.items():
                        if k.lower() in ("content-length", "transfer-encoding",
                                         "connection", "content-encoding"):
                            continue
                        resp.headers[k] = v
                    return resp
        except Exception as e:
            print("[sites] php proxy %s/%s: %r" % (uid, site["id"], e), flush=True)
            return web.Response(status=502, text="site error")
    # static
    rel = tail or "index.html"
    if rel.endswith("/") or rel == "":
        rel += "index.html"
    full = os.path.normpath(os.path.join(dest, rel))
    if not (full == dest or full.startswith(dest + os.sep)):
        return web.Response(status=403, text="forbidden")
    if os.path.isdir(full):
        full = os.path.join(full, "index.html")
    if not os.path.isfile(full):
        idx = os.path.join(dest, "index.html")
        if os.path.isfile(idx):
            full = idx
        else:
            return web.Response(status=404, text="not found")
    return web.FileResponse(full)
