#!/usr/bin/env python3
"""预览端点端到端自测。

运行: python3 scripts/previewtest.py
覆盖:绑定轮次/摘要、相对路径、样式图片同包、缺资源 404、重名拒绝、
      隔离/换轮/恢复原摘要后旧链接全部拒绝、新轮需重新开预览。
"""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "test-maintainer-token"
passed = 0

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00"
       b"\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8"
       b"\xff\xff\x00\x00\x03\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00")


def check(name, cond, detail=""):
    global passed
    if not cond:
        print(f"FAIL  {name}  {detail}")
        sys.exit(1)
    passed += 1
    print(f"ok    {name}")


def make_site_zip(marker="v1"):
    """A site whose HTML only uses relative paths: ./css/site.css, ./img/dot.png."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("dist/index.html", (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<link rel='stylesheet' href='css/site.css'></head>"
            "<body><h1 id='title'>站点 " + marker + "</h1>"
            "<img id='dot' src='img/dot.png' alt='dot'>"
            "<p class='extra'>只有本包样式生效</p>"
            "<script>document.title='should-not-run'</script>"
            "</body></html>"))
        z.writestr("dist/css/site.css",
                   "h1 { color: rgb(12, 34, 56); } .extra { color: rgb(1, 2, 3); }")
        z.writestr("dist/img/dot.png", PNG)
    return buf.getvalue()


def make_dup_zip():
    """Two different entries normalize to the same path -> unservable."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("index.html", "<p>one</p>")
        z.writestr("./index.html", "<p>two</p>")
    return buf.getvalue()


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, method, path, body=None, headers=None, expect=None):
        url = self.base + path
        data = None
        hdrs = dict(headers or {})
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        elif isinstance(body, bytes):
            data = body
        r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r) as resp:
                status, raw = resp.status, resp.read()
                ctype = resp.headers.get("Content-Type", "")
                csp = resp.headers.get("Content-Security-Policy", "")
                cache = resp.headers.get("Cache-Control", "")
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
            ctype = e.headers.get("Content-Type", "")
            csp = e.headers.get("Content-Security-Policy", "")
            cache = e.headers.get("Cache-Control", "")
        if expect is not None:
            check(f"{method} {path} -> {expect}", status == expect,
                  f"got {status}: {raw[:200]}")
        if "application/json" in ctype:
            parsed = json.loads(raw)
        else:
            parsed = raw
        return status, parsed, {"ctype": ctype, "csp": csp, "cache": cache}

    def upload(self, receipt, blob):
        boundary = "----previewtestboundary"
        parts = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"receipt\"\r\n\r\n{receipt}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"bundle\"; filename=\"b.zip\"\r\n"
            f"Content-Type: application/zip\r\n\r\n"
        ).encode() + blob + f"\r\n--{boundary}--\r\n".encode()
        return self.req("POST", "/api/upload", body=parts,
                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                        expect=200)[1]

    def claim(self, key, worker):
        return self.req("POST", "/api/receipts",
                        {"cache_key": key, "worker_id": worker}, expect=200)[1]


def main():
    tmp = tempfile.mkdtemp(prefix="preview-selftest-")
    port = 18732
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "cache.db"),
               PORT=str(port), MAINTAINER_TOKEN=TOKEN)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "app.py")],
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    c = Client(base)
    try:
        for _ in range(100):
            try:
                c.req("GET", "/api/keys")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start")

        key = "frontend-main"
        v1 = make_site_zip("v1")
        v2 = make_site_zip("v2")
        d1 = hashlib.sha256(v1).hexdigest()
        d2 = hashlib.sha256(v2).hexdigest()

        # ---- 命中键开预览 -------------------------------------------------
        c.claim(key, "worker-a")
        up = c.upload(c.claim(key, "worker-a")["receipt"], v1)
        check("v1 首包 available", up["state"] == "available", up)
        check("入口不存在 -> 404",
              c.req("POST", f"/api/keys/{key}/preview", {"entry": "dist/nope.html"})[0] == 404)
        check("入口非 HTML -> 400",
              c.req("POST", f"/api/keys/{key}/preview", {"entry": "dist/css/site.css"})[0] == 400)
        check("入口越界 -> 400",
              c.req("POST", f"/api/keys/{key}/preview", {"entry": "../index.html"})[0] == 400)
        check("未命中的键不能开预览",
              c.req("POST", "/api/keys/never-seen/preview", {"entry": "dist/index.html"})[0] == 409)

        st, open1, _ = c.req("POST", f"/api/keys/{key}/preview",
                             {"entry": "dist/index.html"}, expect=200)
        check("预览链接绑定轮次与摘要",
              open1["round"] == 1 and open1["digest"] == d1
              and f"/preview/{open1['token']}/dist/index.html" == open1["preview_url"], open1)
        url1 = open1["preview_url"]
        tok1 = open1["token"]

        # ---- 页面、样式、图片都来自同一份 ZIP,相对路径照常 -------------
        st, page, hdr = c.req("GET", url1, expect=200)
        check("页面 HTML 来自包内入口",
              "站点 v1".encode() in page and b"css/site.css" in page and b"img/dot.png" in page, page[:120])
        check("页面带禁用脚本沙箱 CSP",
              "sandbox" in hdr["csp"] and "script-src 'none'" in hdr["csp"], hdr["csp"])
        st, css, hdr = c.req("GET", f"{url1.rsplit('/', 1)[0]}/css/site.css", expect=200)
        check("相对样式路径命中本包 CSS",
              b"rgb(12, 34, 56)" in css and hdr["ctype"].startswith("text/css"), (hdr, css))
        check("样式响应同样受 CSP 约束", "img-src 'self'" in hdr["csp"], hdr["csp"])
        check("预览资源禁止缓存", hdr["cache"] == "no-store", hdr["cache"])
        st, png, hdr = c.req("GET", f"{url1.rsplit('/', 1)[0]}/img/dot.png", expect=200)
        check("相对图片路径命中本包图片",
              png == PNG and hdr["ctype"].startswith("image/png"), (hdr, png[:20]))

        # ---- 缺失资源 404 --------------------------------------------------
        c.req("GET", f"{url1.rsplit('/', 1)[0]}/css/missing.css", expect=404)
        check("缺失样式 404", True)
        c.req("GET", f"{url1.rsplit('/', 1)[0]}/img/missing.png", expect=404)
        check("缺失图片 404", True)
        c.req("GET", f"/preview/{tok1}/../../etc/passwd", expect=404)
        check("越界资源 404", True)

        # ---- 重名路径拒绝预览 ---------------------------------------------
        dkey = "dup-key"
        c.claim(dkey, "worker-a")
        c.upload(c.claim(dkey, "worker-a")["receipt"], make_dup_zip())
        check("ZIP 内重名路径 -> 拒绝开预览",
              c.req("POST", f"/api/keys/{dkey}/preview",
                    {"entry": "index.html"})[0] == 409)

        # ---- 同轮摘要冲突隔离 -> 旧链接拒绝 ---------------------------------
        c.upload(c.claim(key, "worker-b")["receipt"], v2)
        c.req("GET", url1, expect=410)
        check("隔离后旧页面链接拒绝", True)
        c.req("GET", f"{url1.rsplit('/', 1)[0]}/css/site.css", expect=410)
        check("隔离后旧资源链接拒绝", True)
        check("隔离后开预览被拒",
              c.req("POST", f"/api/keys/{key}/preview", {"entry": "dist/index.html"})[0] == 409)

        # ---- 换轮:即使恢复原摘要也要重新开预览 -----------------------------
        _, rv, _ = c.req("POST", f"/api/keys/{key}/reverify", {"token": TOKEN}, expect=200)
        check("开启第 2 轮复验", rv["round"] == 2, rv)
        c.req("GET", url1, expect=410)
        check("换轮后(未恢复)旧页面链接拒绝", True)
        c.req("GET", f"{url1.rsplit('/', 1)[0]}/img/dot.png", expect=410)
        check("换轮后(未恢复)旧资源链接拒绝", True)

        # v1 在新轮恢复:摘要回到原值,但预览链接必须失效
        for w in ("worker-a", "worker-b"):
            c.upload(c.claim(key, w)["receipt"], v1)
        _, q, _ = c.req("GET", f"/api/keys/{key}")
        check("第 2 轮以原摘要 v1 恢复", q["hit"] and q["round"] == 2 and q["digest"] == d1, q)
        c.req("GET", url1, expect=410)
        check("新轮恢复到原摘要后旧页面链接仍拒绝", True)
        c.req("GET", f"{url1.rsplit('/', 1)[0]}/css/site.css", expect=410)
        check("新轮恢复到原摘要后旧资源链接仍拒绝", True)

        st, open2, _ = c.req("POST", f"/api/keys/{key}/preview",
                             {"entry": "dist/index.html"}, expect=200)
        check("新轮需重新开预览", open2["round"] == 2 and open2["token"] != tok1, open2)
        st, page2, _ = c.req("GET", open2["preview_url"], expect=200)
        check("重新开的预览可打开原摘要页面", "站点 v1".encode() in page2, page2[:120])

        # ---- 页面列表接口给出命中键的可选入口 -----------------------------
        _, page, _ = c.req("GET", "/")
        check("主页含预览表单入口", b'id="v-entry"' in page and "openPreview" in page.decode())
        c.req("GET", "/preview/" + tok1, expect=410)
        check("无尾斜杠旧链接同样拒绝", True)

        print(f"\n全部通过:{passed} 项检查")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
