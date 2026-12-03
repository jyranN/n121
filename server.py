#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
N12.1 云端版后端（Render + Supabase Storage，纯标准库）
- 媒体/封面/元数据 全部存 Supabase Storage 私有桶（不依赖数据库，无需建表）
- 分享状态存在 _meta/<token>.json 里
- 一次性链接 / 退出销毁 / 管理员登录 与原版一致

环境变量：
  ADMIN_PASSWORD
  SUPABASE_URL          https://<ref>.supabase.co
  SUPABASE_SERVICE_KEY  sb_secret_... 或 service_role
  BUCKET                默认 n121
  PORT
"""
import os, sys, json, time, hashlib, mimetypes, re, io, zipfile, secrets
import urllib.request, urllib.error, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote

ROOT = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(ROOT, "public")
if not os.path.isdir(PUBLIC):
    PUBLIC = os.path.join(os.path.dirname(ROOT), "public")

SB = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
BUCKET = os.environ.get("BUCKET", "n121")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
PORT = int(os.environ.get("PORT", "8000"))
SIGN_EXPIRES = int(os.environ.get("SIGN_EXPIRES", "21600"))
META_PREFIX = "_meta/"

def admin_hash(pw): return hashlib.sha256(("admin::" + pw).encode()).hexdigest()
def html_escape(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def page(title, msg, code=200):
    body = ("<!doctype html><html><head><meta charset='utf-8'><meta name=robots content='noindex'><title>%s</title>"
            "<style>body{background:#0a0d12;color:#dfe7f2;font-family:-apple-system,'PingFang SC',sans-serif;"
            "display:flex;align-items:center;justify-content:center;height:100vh;margin:0;flex-direction:column;gap:12px}"
            "h1{font-size:20px}p{color:#8b98ab;font-size:14px}</style></head>"
            "<body><h1>%s</h1><p>%s</p></body></html>") % (html_escape(title), html_escape(title), html_escape(msg))
    return code, body.encode("utf-8")

# ---------------- Supabase Storage helpers ----------------
def _req(method, url, data=None, headers=None, raw=False, timeout=120):
    h = {"apikey": KEY, "Authorization": "Bearer " + KEY}
    if headers: h.update(headers)
    body = None
    if data is not None:
        if raw: body = data
        else:
            body = json.dumps(data).encode(); h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
        if not b: return None
        try: return json.loads(b)
        except Exception: return b

def obj_url(path):
    return SB + "/storage/v1/object/" + BUCKET + "/" + quote(path)

def storage_put_bytes(path, body, ctype):
    return _req("POST", obj_url(path), data=body, headers={"Content-Type": ctype, "x-upsert": "true"}, raw=True)

def storage_get_json(path):
    try:
        r = _req("GET", obj_url(path), timeout=30)
    except Exception:
        return None
    return r if isinstance(r, dict) else None

def storage_put_json(path, obj):
    return storage_put_bytes(path, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json")

def storage_get_bytes(path, timeout=120):
    return _req("GET", obj_url(path), timeout=timeout)

def storage_delete(paths):
    paths = [p for p in dict.fromkeys(paths) if p]
    if not paths: return
    try: _req("DELETE", SB + "/storage/v1/object/" + BUCKET, data={"prefixes": paths})
    except Exception: pass

def storage_list(prefix):
    try:
        r = _req("POST", SB + "/storage/v1/object/list/" + BUCKET,
                 data={"prefix": prefix, "limit": 500, "offset": 0})
        return r if isinstance(r, list) else []
    except Exception:
        return []

def full_url(u):
    if u.startswith("http"): return u
    if u.startswith("/storage/v1"): return SB + u
    return SB + "/storage/v1" + u

def sign_paths(paths, expires=SIGN_EXPIRES):
    paths = [p for p in dict.fromkeys(paths) if p]
    if not paths: return {}
    try:
        data = _req("POST", SB + "/storage/v1/object/sign/" + BUCKET, data={"expiresIn": expires, "paths": paths})
    except Exception:
        return {}
    out = {}
    if isinstance(data, list):
        for it in data:
            p = it.get("path"); u = it.get("signedURL") or it.get("signedUrl")
            if p and u: out[p] = full_url(u)
    return out

# ---------------- share meta ----------------
def meta_path(token): return META_PREFIX + token + ".json"
def get_share(token): return storage_get_json(meta_path(token))
def save_share(token, meta): storage_put_json(meta_path(token), meta)

# ---------------- handler ----------------
class H(BaseHTTPRequestHandler):
    server_version = "N121Cloud/1.1"
    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _cookies(self):
        raw = self.headers.get("Cookie", ""); out = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1); out[k] = v
        return out

    def _is_admin(self, ck): return ck.get("admin") == admin_hash(ADMIN_PASSWORD)

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try: self.wfile.write(body)
            except Exception: pass

    def _json(self, obj, code=200, extra=None):
        h = {"Cache-Control": "no-store"}
        if extra: h.update(extra)
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", h)

    def _file(self, path, ctype):
        if not os.path.isfile(path): return self._send(*page("404", "文件不存在", 404))
        with open(path, "rb") as f: body = f.read()
        self._send(200, body, ctype)

    def do_GET(self):
        u = urlparse(self.path); path = u.path; q = parse_qs(u.query); ck = self._cookies()
        if path == "/robots.txt":
            return self._send(200, b"User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
        if path == "/":
            self.send_response(302); self.send_header("Location", "/admin"); self.end_headers(); return
        if path in ("/admin", "/admin/"):
            return self._file(os.path.join(PUBLIC, "admin.html"), "text/html; charset=utf-8")
        m = re.match(r"^/s/([A-Za-z0-9_\-]+)$", path)
        if m: return self._serve_share(m.group(1), ck)
        m = re.match(r"^/api/([A-Za-z0-9_\-]+)/manifest$", path)
        if m: return self._manifest(m.group(1), ck)
        m = re.match(r"^/api/([A-Za-z0-9_\-]+)/zip$", path)
        if m: return self._zip(m.group(1), ck)
        m = re.match(r"^/vendor/([A-Za-z0-9_.\-]+)$", path)
        if m:
            fp = os.path.join(PUBLIC, "vendor", os.path.basename(m.group(1)))
            if os.path.isfile(fp): return self._file(fp, mimetypes.guess_type(fp)[0] or "application/octet-stream")
            return self._send(*page("404", "资源不存在", 404))
        if path == "/admin/api/list":
            return self._admin_list(ck)
        if path == "/__diag":
            sys.stderr.write("DIAG: " + "&".join("%s=%s" % (k, v[0]) for k, v in q.items()) + "\n")
            return self._send(204, b"", "text/plain")
        return self._send(*page("404", "页面不存在", 404))

    def do_POST(self):
        u = urlparse(self.path); path = u.path; q = parse_qs(u.query); ck = self._cookies()
        if path == "/admin/api/login":
            pw = q.get("pw", [""])[0]
            if pw == ADMIN_PASSWORD:
                return self._json({"ok": True}, extra={"Set-Cookie": "admin=%s; Path=/; HttpOnly; SameSite=Lax" % admin_hash(pw)})
            return self._json({"ok": False, "error": "密码错误"}, 403)
        if not self._is_admin(ck):
            m = re.match(r"^/api/([A-Za-z0-9_\-]+)/destroy$", path)
            if m: return self._destroy(m.group(1), ck)
            return self._json({"ok": False, "error": "未登录"}, 401)
        return self._json({"ok": False, "error": "not found"}, 404)

    def _serve_share(self, token, ck):
        sh = get_share(token)
        if not sh or sh.get("destroyed"):
            return self._send(*page("已销毁", "该作品已被销毁，链接永久失效。", 410))
        if not sh.get("preview"):
            if sh.get("opened") and ck.get("sid") != token:
                return self._send(*page("链接已使用", "这是一次性链接，已经被打开过，无法再次查看。", 410))
            if not sh.get("opened"):
                sh["opened"] = 1; sh["opened_at"] = time.time(); save_share(token, sh)
        with open(os.path.join(PUBLIC, "app.html"), "rb") as f: body = f.read()
        return self._send(200, body, "text/html; charset=utf-8",
                          {"Set-Cookie": "sid=%s; Path=/; HttpOnly; SameSite=Lax" % token,
                           "Cache-Control": "no-store, max-age=0"})

    def _manifest(self, token, ck):
        sh = get_share(token)
        if not sh or sh.get("destroyed"):
            return self._json({"ok": False, "error": "destroyed"}, 410)
        if ck.get("sid") != token and not self._is_admin(ck):
            return self._json({"ok": False, "error": "unauthorized"}, 401)
        files = sh.get("files", [])
        paths = []
        for r in files:
            paths.append(r.get("path"))
            if r.get("poster_path"): paths.append(r.get("poster_path"))
        signed = sign_paths(paths)
        media = [{"id": i, "kind": r.get("kind"), "url": signed.get(r.get("path"), ""),
                  "poster": signed.get(r.get("poster_path"), "") if r.get("poster_path") else ""}
                 for i, r in enumerate(files)]
        return self._json({"ok": True, "title": sh.get("title"), "media": media})

    def _zip(self, token, ck):
        sh = get_share(token)
        if not sh or sh.get("destroyed"):
            return self._send(*page("已销毁", "该作品已被销毁。", 410))
        if ck.get("sid") != token and not self._is_admin(ck):
            return self._send(*page("无权访问", "请通过分享链接打开。", 403))
        files = sh.get("files", [])
        signed = sign_paths([r.get("path") for r in files], 3600)
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="N12.1-media.zip"')
        self.end_headers()
        try:
            zf = zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED, allowZip64=True)
        except Exception:
            return
        for r in files:
            url = signed.get(r.get("path"))
            if not url: continue
            try:
                with urllib.request.urlopen(url, timeout=60) as resp:
                    zi = zipfile.ZipInfo(r.get("filename")); zi.compress_type = zipfile.ZIP_STORED
                    with zf.open(zi, "w") as dest:
                        while True:
                            chunk = resp.read(262144)
                            if not chunk: break
                            dest.write(chunk)
            except Exception:
                continue
        try: zf.close()
        except Exception: pass

    def _destroy(self, token, ck):
        if ck.get("sid") != token and not self._is_admin(ck):
            return self._json({"ok": False, "error": "unauthorized"}, 401)
        sh = get_share(token)
        if sh and sh.get("preview"):
            return self._json({"ok": True, "destroyed": True, "preview": True})
        if sh and not sh.get("destroyed"):
            paths = [meta_path(token)]
            for r in sh.get("files", []):
                if r.get("path"): paths.append(r.get("path"))
                if r.get("poster_path"): paths.append(r.get("poster_path"))
            storage_delete(paths)
        return self._json({"ok": True, "destroyed": True})

    def _admin_list(self, ck):
        if not self._is_admin(ck): return self._json({"ok": False}, 401)
        shares = []
        for it in storage_list(META_PREFIX):
            name = it.get("name") or ""
            if not name.endswith(".json"): continue
            token = name[:-5]
            sh = get_share(token)
            if sh: shares.append({"token": token, "title": sh.get("title"), "opened": sh.get("opened", 0), "destroyed": sh.get("destroyed", 0)})
        return self._json({"ok": True, "shares": shares})

def main():
    if not SB or not KEY:
        sys.stderr.write("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY\n"); sys.exit(1)
    if ADMIN_PASSWORD in ("admin123", "", "password") or len(ADMIN_PASSWORD) < 8:
        sys.stderr.write("*** 警告：管理员密码过弱 ***\n")
    print("N12.1 cloud(storage-only) on :%d bucket=%s" % (PORT, BUCKET))
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()

if __name__ == "__main__":
    main()
