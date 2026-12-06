#!/usr/bin/env python3
"""真实浏览器(Playwright/Chromium)冒烟:确认预览内样式、图片由本包加载,
脚本被 CSP 拦下,缺资源返回 404,换轮后旧链接拒绝。

运行: PYTHONPATH=<site-packages> python3 scripts/browsertest.py
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "browser-token"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00"
       b"\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8"
       b"\xff\xff\x00\x00\x03\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00")


def site_zip_for(label="预览标题"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("site/index.html", (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<link rel='stylesheet' href='css/site.css'></head><body>"
            f"<h1 id='title'>{label}</h1>"
            "<img id='dot' src='img/dot.png'>"
            "<p id='probe'>PROBE</p>"
            "<script>document.getElementById('probe').textContent='SCRIPT-RAN';"
            "document.title='SCRIPT-RAN';</script>"
            "</body></html>"))
        z.writestr("site/css/site.css",
                   "#title { color: rgb(12, 34, 56); }")
        z.writestr("site/img/dot.png", PNG)
    return buf.getvalue()


def site_zip():
    return site_zip_for()


def site_zip_v2():
    return site_zip_for("冲突版本")


def api(base, method, path, body=None):
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    hdrs = {"Content-Type": "application/json"} if isinstance(body, dict) else {}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def upload(base, receipt, blob):
    boundary = "----browserboundary"
    parts = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"receipt\"\r\n\r\n{receipt}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"bundle\"; filename=\"b.zip\"\r\n"
        f"Content-Type: application/zip\r\n\r\n"
    ).encode() + blob + f"\r\n--{boundary}--\r\n".encode()
    r = urllib.request.Request(base + "/api/upload", data=parts,
                               headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                               method="POST")
    with urllib.request.urlopen(r) as resp:
        return json.loads(resp.read())


def main():
    tmp = tempfile.mkdtemp(prefix="browser-selftest-")
    port = 18733
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "cache.db"),
               PORT=str(port), MAINTAINER_TOKEN=TOKEN)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "app.py")],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                api(base, "GET", "/api/keys")
                break
            except Exception:
                time.sleep(0.1)
        key = "browser-key"
        blob = site_zip()
        for worker in ("w1",):
            _, raw = api(base, "POST", "/api/receipts",
                         {"cache_key": key, "worker_id": worker})
            upload(base, json.loads(raw)["receipt"], blob)
        _, raw = api(base, "POST", f"/api/keys/{key}/preview", {"entry": "site/index.html"})
        opened = json.loads(raw)
        url = base + opened["preview_url"]

        results = {}
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context()
            page = ctx.new_page()
            errors = []
            page.on("console", lambda m: errors.append(f"console:{m.type}:{m.text}"))
            page.on("pageerror", lambda e: errors.append(f"pageerror:{e}"))
            requested = []
            page.on("response", lambda r: requested.append((r.url, r.status)))
            page.goto(url)
            page.wait_for_load_state("networkidle")

            results["title"] = page.title()
            results["probe"] = page.text_content("#probe")
            results["color"] = page.evaluate(
                "getComputedStyle(document.getElementById('title')).color")
            results["img_ok"] = page.evaluate(
                "(() => { const i = document.getElementById('dot');"
                " return i.complete && i.naturalWidth > 0; })()")
            results["img_src"] = page.evaluate(
                "document.getElementById('dot').currentSrc")
            results["stylesheet"] = page.evaluate(
                "(() => { const l = document.querySelector('link');"
                " return l && l.sheet ? l.href : null; })()")
            results["console"] = errors
            results["requests"] = list(requested)

            # 页面内 fetch 被 connect-src 'none' 拦下,这是预期的沙箱约束
            try:
                page.evaluate("fetch('css/absent.css').then(r => r.status)")
                results["connect_policy"] = "allowed"
            except Exception as e:
                results["connect_policy"] = "blocked:" + str(e).split("\n")[0]
            # 缺资源由服务端返回 404(用无沙箱的请求上下文验证)
            r404 = ctx.request.get(url.rsplit("/", 1)[0] + "/css/absent.css")
            results["missing_status"] = r404.status
            # 越权脚本:页面内注入 script 节点,沙箱 + CSP 应拦下执行。
            # 注意 page.evaluate 本身走调试通道、不受 CSP 限制,不能用来判断。
            results["injected_script_status"] = page.evaluate(
                "(() => { window.__injected = 0;"
                " const s = document.createElement('script');"
                " s.textContent = 'window.__injected = 1';"
                " document.body.appendChild(s);"
                " return window.__injected; })()")

            # 在原页选命中的键、填入口、打开预览(完整浏览器流程)
            ui = ctx.new_page()
            ui.goto(base + "/")
            ui.wait_for_function(
                "() => document.querySelectorAll('#keys tbody tr').length > 0")
            row = ui.locator("#keys tbody tr").first
            row.click()
            ui.fill("#v-entry", "site/index.html")
            ui.click("#v-open")
            ui.wait_for_selector("#v-link a")
            ui_link = ui.locator("#v-link a").first.get_attribute("href")
            results["ui_link"] = ui_link
            ui.goto(base + ui_link)
            results["ui_color"] = ui.evaluate(
                "getComputedStyle(document.getElementById('title')).color")
            results["ui_probe"] = ui.text_content("#probe")

            # 打开预览后,隔离该键(同轮不同摘要),旧链接必须拒绝
            _, raw = api(base, "POST", "/api/receipts",
                         {"cache_key": key, "worker_id": "w2"})
            upload(base, json.loads(raw)["receipt"], site_zip_v2())
            page.goto(url)
            page.wait_for_load_state("domcontentloaded")
            results["after_conflict_body"] = page.evaluate(
                "document.body ? document.body.innerText : ''")
            r_asset = ctx.request.get(url.rsplit("/", 1)[0] + "/css/site.css")
            results["after_conflict_asset"] = r_asset.status
            ctx.close()
            browser.close()

        print(json.dumps(results, ensure_ascii=False, indent=2))

        ok = True
        def expect(name, cond, detail=""):
            nonlocal ok
            print(("ok    " if cond else "FAIL  ") + name + ("" if cond else f"  {detail}"))
            ok = ok and cond

        expect("页面标题未被脚本改写", results["title"] not in ("SCRIPT-RAN",))
        expect("包内脚本未执行", results["probe"] == "PROBE")
        expect("本包样式生效(颜色 rgb(12, 34, 56))",
               results["color"] == "rgb(12, 34, 56)")
        expect("本包图片已加载", results["img_ok"] is True)
        expect("图片来自本包预览 URL", "/preview/" in results["img_src"])
        expect("样式表来自本包预览 URL", results["stylesheet"]
               and "/preview/" in results["stylesheet"])
        expect("缺失资源请求返回 404", results["missing_status"] == 404)
        expect("页面内 fetch 被沙箱连接策略拦下",
               str(results["connect_policy"]).startswith("blocked"))
        expect("页面内注入脚本被沙箱/CSP 拦下",
               results["injected_script_status"] == 0)
        expect("原页选中命中键后可打开预览链接",
               results["ui_link"] and "/preview/" in results["ui_link"], results["ui_link"])
        expect("原页打开的预览样式生效", results["ui_color"] == "rgb(12, 34, 56)")
        expect("原页打开的预览脚本未执行", results["ui_probe"] == "PROBE")
        expect("隔离后旧预览链接在浏览器中显示拒绝",
               "no longer matches" in results["after_conflict_body"]
               or "查看" in results["after_conflict_body"], results["after_conflict_body"])
        expect("隔离后旧资源链接返回 410",
               results["after_conflict_asset"] == 410, results["after_conflict_asset"])
        nonws = [u for u, s in results["requests"] if s >= 400]
        expect("页面加载无 4xx/5xx 请求", not nonws)
        sys.exit(0 if ok else 1)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
