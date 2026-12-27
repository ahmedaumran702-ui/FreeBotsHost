"""Cloudflare Pages hosting for static user sites.

A static site is deployed as a Pages project named uh-<uid>-<sid> and served at
https://<project>.pages.dev. Cloudflare holds the files, so a bot restart loses
nothing and the link stays up while the free Render instance is asleep.

PHP sites never come here: they keep running on the bot's own server.
"""
import base64
import json
import mimetypes
import os

import aiohttp
from blake3 import blake3

import config

API = "https://api.cloudflare.com/client/v4"


class CFError(Exception):
    pass


LAST = {}          # last deployment result, for the boot selftest log


def enabled():
    return bool(config.CLOUDFLARE_API_TOKEN and config.CLOUDFLARE_ACCOUNT_ID)


def project_name(uid, sid, slug=None):
    """The Pages project name: the user's chosen name when there is one."""
    if slug:
        return slug
    return "%s%s-%s" % (config.SITE_PROJECT_PREFIX, uid, sid)


async def project_taken(name):
    """True when a Pages project with this name already exists in the account."""
    if not enabled():
        return False
    timeout = aiohttp.ClientTimeout(total=40)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            await _call(session, "GET", "/accounts/%s/pages/projects/%s"
                        % (_account(), name))
            return True
        except CFError:
            return False


def site_url(project):
    return "https://%s.pages.dev" % project


def _headers():
    return {"Authorization": "Bearer %s" % config.CLOUDFLARE_API_TOKEN}


def _account():
    return config.CLOUDFLARE_ACCOUNT_ID


async def _call(session, method, path, body=None):
    url = API + path
    async with session.request(method, url, headers=_headers(), json=body) as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            raise CFError("HTTP %s" % r.status)
    if not data.get("success"):
        errs = data.get("errors") or [{}]
        raise CFError((errs[0].get("message") or ("HTTP %s" % r.status))[:160])
    return data.get("result")


def _collect(root):
    files = {}
    for dirpath, _, names in os.walk(root):
        for name in names:
            full = os.path.join(dirpath, name)
            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
            with open(full, "rb") as fh:
                files[rel] = fh.read()
    return files


async def _jwt_post(session, path, payload, token):
    """POST with an upload JWT; falls back to the API token."""
    for auth in ({"Authorization": "Bearer %s" % token}, _headers()):
        async with session.post(API + path, headers=auth, json=payload) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                raise CFError("HTTP %s" % r.status)
        if data.get("success"):
            return data.get("result")
    errs = data.get("errors") or [{}]
    raise CFError((errs[0].get("message") or "upload failed")[:160])


async def deploy(root, project):
    """Upload a directory to the Pages asset store and deploy it.

    Cloudflare no longer accepts files inside the deployment request: each file
    goes to the asset store keyed by its hash, then the deployment carries a
    manifest of path -> hash.
    """
    if not enabled():
        raise CFError("Cloudflare is not configured")
    files = _collect(root)
    if not files:
        raise CFError("empty site")
    entries = []
    manifest = {}
    for rel, content in sorted(files.items()):
        b64 = base64.b64encode(content).decode("ascii")
        # Cloudflare keys assets exactly like wrangler does: blake3 over the
        # base64 body followed by the extension (no dot), hex, first 32 chars.
        ext = os.path.splitext(rel)[1][1:]
        h = blake3((b64 + ext).encode("utf-8")).hexdigest()[:32]
        manifest[rel] = h
        ctype = mimetypes.guess_type(rel)[0] or "application/octet-stream"
        entries.append({"key": h, "value": b64, "base64": True,
                        "metadata": {"contentType": ctype}})
    acc = _account()
    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            await _call(session, "GET", "/accounts/%s/pages/projects/%s" % (acc, project))
        except CFError:
            await _call(session, "POST", "/accounts/%s/pages/projects" % acc,
                       {"name": project, "production_branch": "main"})
        tok = await _call(session, "GET",
                          "/accounts/%s/pages/projects/%s/upload-token" % (acc, project))
        jwt = tok.get("jwt") if isinstance(tok, dict) else tok
        if not jwt:
            raise CFError("no upload token")
        for i in range(0, len(entries), 40):
            await _jwt_post(session, "/pages/assets/upload", entries[i:i + 40], jwt)
        await _jwt_post(session, "/pages/assets/upsert-hashes",
                        {"hashes": list(manifest.values())}, jwt)
        form = aiohttp.FormData()
        form.add_field("manifest", json.dumps(manifest),
                       content_type="application/json")
        form.add_field("branch", "main")
        url = API + "/accounts/%s/pages/projects/%s/deployments" % (acc, project)
        async with session.post(url, headers=_headers(), data=form) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                raise CFError("HTTP %s" % r.status)
    if not data.get("success"):
        errs = data.get("errors") or [{}]
        raise CFError((errs[0].get("message") or "deploy failed")[:160])
    res = data.get("result") or {}
    LAST.clear()
    LAST.update({"id": res.get("id"), "stage": res.get("latest_stage"),
                 "status": res.get("status"), "url": res.get("url"),
                 "files": len(files), "assets": len(manifest)})
    return site_url(project), len(files)


async def delete_project(project):
    """Delete a Pages project. True when it is gone or was never there."""
    if not enabled() or not project:
        return False
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            await _call(session, "DELETE",
                        "/accounts/%s/pages/projects/%s" % (_account(), project))
            return True
        except CFError:
            return False


async def count_projects():
    """How many Pages projects the account holds, or -1 when unknown."""
    if not enabled():
        return -1
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            result = await _call(session, "GET",
                                 "/accounts/%s/pages/projects" % _account())
        except CFError:
            return -1
    return len(result or [])


async def selftest():
    """Create, deploy, check and delete one throwaway project.

    Used at boot when CF_SELFTEST is set, so the pipeline can be proven from the
    Render log without touching any user's site or chat.
    """
    name = "%sselftest" % config.SITE_PROJECT_PREFIX
    page = ("<!doctype html><html><head><meta charset=\"utf-8\">"
            "<title>UltraHost selftest</title></head>"
            "<body><h1>UltraHost Cloudflare selftest</h1></body></html>")
    root = os.path.join(config.DATA_DIR, "selftest")
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(page)
    url, count = await deploy(root, name)
    status = "unreachable"
    ok = False
    timeout = aiohttp.ClientTimeout(total=30)
    for _ in range(24):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url + "/") as r:
                    status = str(r.status)
                    body = await r.text()
            if r.status == 200 and "UltraHost Cloudflare selftest" in body:
                ok = True
                break
        except Exception as e:
            status = "err %s" % str(e)[:60]
        await __import__("asyncio").sleep(5)
    # Keep the project when the page did not answer, so the link can be looked at.
    deleted = await delete_project(name) if ok else False
    return {"url": url, "files": count, "status": status,
            "deleted": deleted, "ok": ok, "dep": dict(LAST)}
