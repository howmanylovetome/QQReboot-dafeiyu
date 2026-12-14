#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""大肥鱼 · 抖音浏览器代理（宿主机侧，Playwright + 本机 Edge/Chrome）

为什么跑在宿主机：AstrBot 在容器里，没有浏览器也没有图形界面。
插件（容器内）通过 http://host.docker.internal:7980 调用本代理。

用法（首次先装依赖，不下载任何浏览器内核）：
    python -m pip install playwright          # 只用本机已装的 Edge(channel=msedge)
    python douyin_browser.py --login          # 有头模式扫码，登录态存到 user-data-dir
    python douyin_browser.py --serve --port 7980

安全边界：
- 默认不自动评论（--auto-comment 才开，且受 max-daily-comments 硬限制）
- 单次最多刷 3~5 条，每条随机停留 8~20 秒
- 检测到验证码 / 登录失效 → 立刻中止并返回 error，由插件转告主人，绝不死循环
- 所有状态落在 <InstallDir>/data/douyin_state.json，绝不入库
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
import traceback
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0"
)
BROWSER_CHANNELS = ("msedge", "chrome")
STATE_LOCK = threading.Lock()
BROWSER_LOCK = threading.Lock()


# ---------------------------------------------------------------- 路径与状态


def default_install_dir() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent):
        manifest = cand / ".dafeiyu-install.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                p = str(data.get("installDir") or "").strip()
                if p:
                    return Path(p.replace("/", os.sep))
            except Exception:
                pass
    return here.parent


def paths(install_dir: Path) -> tuple[Path, Path, Path]:
    data = install_dir / "data"
    data.mkdir(parents=True, exist_ok=True)
    return data / "douyin_profile", data / "douyin_state.json", data / "douyin_shots"


def load_state(state_file: Path) -> dict:
    today = date.today().isoformat()
    st = {}
    if state_file.is_file():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            st = {}
    if not isinstance(st, dict):
        st = {}
    if st.get("date") != today:
        st = {"date": today, "comments": 0, "browses": 0, "last_comment_at": 0, "last_login_at": st.get("last_login_at", 0)}
    st.setdefault("comments", 0)
    st.setdefault("browses", 0)
    return st


def save_state(state_file: Path, st: dict) -> None:
    try:
        state_file.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 浏览器


class DouyinBrowser:
    def __init__(self, install_dir: Path, headless: bool = True):
        self.profile, self.state_file, self.shot_dir = paths(install_dir)
        self.headless = headless
        self.state = load_state(self.state_file)
        self.shot_dir.mkdir(parents=True, exist_ok=True)

    # -- 内部：开一个持久化上下文（cookie 自动落盘）--
    def _context(self):
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        last_err = None
        for channel in BROWSER_CHANNELS:
            try:
                ctx = pw.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile),
                    channel=channel,
                    headless=self.headless,
                    timeout=60_000,
                    args=["--no-first-run", "--no-default-browser-check", "--disable-blink-features=AutomationControlled"],
                    viewport={"width": 1280, "height": 820},
                )
                ctx.set_default_timeout(30_000)
                return pw, ctx
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                continue
        try:
            pw.stop()
        except Exception:
            pass
        raise RuntimeError(f"找不到可用的 Edge/Chrome（{last_err}）")

    def _logged_in(self, ctx) -> bool:
        try:
            names = {c.get("name") for c in ctx.cookies("https://www.douyin.com")}
            return "sessionid" in names or "sessionid_ss" in names
        except Exception:
            return False

    @staticmethod
    def _blocked(page) -> str | None:
        try:
            url = page.url or ""
            if any(k in url for k in ("verify", "captcha", "login/guide")):
                return f"被重定向到验证页：{url[:120]}"
            body = page.inner_text("body", timeout=5000) or ""
        except Exception:
            return None
        for kw in ("请完成验证", "安全验证", "拖动滑块", "验证码"):
            if kw in body:
                return f"页面出现{kw}"
        return None

    # -- 登录 --
    def login(self, timeout_sec: int = 180) -> dict:
        with BROWSER_LOCK:
            pw, ctx = self._context_headful()
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=60_000)
                deadline = time.time() + timeout_sec
                while time.time() < deadline:
                    if self._logged_in(ctx):
                        self.state["last_login_at"] = int(time.time())
                        save_state(self.state_file, self.state)
                        return {"ok": True, "msg": "登录成功，Cookie 已持久化", "profile": str(self.profile)}
                    time.sleep(3)
                return {"ok": False, "error": "扫码超时，请重新运行 --login"}
            finally:
                try:
                    ctx.close()
                finally:
                    pw.stop()

    def _context_headful(self):
        self.headless = False
        return self._context()

    # -- 刷推荐流 --
    def browse(
        self,
        count: int = 3,
        dwell: tuple[int, int] = (8, 20),
        auto_comment: bool = False,
        max_daily_comments: int = 8,
        comment_fn=None,
        like: bool = False,
    ) -> dict:
        count = max(1, min(5, int(count)))
        with BROWSER_LOCK:
            if not self._logged_in_quick():
                return {"ok": False, "error": "抖音未登录，先发「登录抖音」扫码"}
            pw, ctx = self._context()
            items: list[dict] = []
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto("https://www.douyin.com/?recommend=1", wait_until="domcontentloaded", timeout=60_000)
                time.sleep(random.uniform(2, 4))
                blocked = self._blocked(page)
                if blocked:
                    return {"ok": False, "error": blocked}

                seen: set[str] = set()
                for i in range(count):
                    hrefs = page.eval_on_selector_all(
                        "a[href*='/video/']", "els => els.map(e => e.href)"
                    )
                    hrefs = [h for h in hrefs if h not in seen]
                    if not hrefs:
                        break
                    url = hrefs[min(i, len(hrefs) - 1)]
                    seen.add(url)

                    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    time.sleep(1.5)
                    blocked = self._blocked(page)
                    if blocked:
                        return {"ok": False, "error": blocked, "items": items}

                    title = ""
                    for sel in ("[data-e2e='video-desc']", "h1", "meta[property='og:title']"):
                        try:
                            if sel.startswith("meta"):
                                title = page.get_attribute(sel, "content") or ""
                            else:
                                title = page.inner_text(sel, timeout=3000) or ""
                            if title.strip():
                                break
                        except Exception:
                            continue
                    author = ""
                    for sel in ("[data-e2e='video-author']", "[data-e2e='user-name']"):
                        try:
                            author = page.inner_text(sel, timeout=2000) or ""
                            if author.strip():
                                break
                        except Exception:
                            continue
                    comments = []
                    try:
                        nodes = page.query_selector_all("[data-e2e='comment-item']")
                        for n in nodes[:3]:
                            txt = (n.inner_text() or "").strip().split("\n")[0]
                            if txt:
                                comments.append(txt[:80])
                    except Exception:
                        pass

                    item = {
                        "url": page.url.split("?")[0],
                        "title": title.strip()[:80],
                        "author": author.strip()[:30],
                        "comments": comments,
                        "comment": "",
                        "liked": False,
                    }

                    if like:
                        try:
                            page.click("[data-e2e='video-like']", timeout=2500)
                            item["liked"] = True
                        except Exception:
                            pass

                    if auto_comment and comment_fn is not None:
                        with STATE_LOCK:
                            self.state = load_state(self.state_file)
                            allowed = int(self.state.get("comments", 0)) < int(max_daily_comments)
                        if allowed:
                            text = comment_fn(item)
                            if text:
                                ok = self._post_comment(page, text)
                                if ok:
                                    item["comment"] = text
                                    with STATE_LOCK:
                                        self.state["comments"] = int(self.state.get("comments", 0)) + 1
                                        self.state["last_comment_at"] = int(time.time())
                                        save_state(self.state_file, self.state)
                                else:
                                    item["comment"] = ""

                    items.append(item)
                    time.sleep(random.uniform(*dwell))

                with STATE_LOCK:
                    self.state["browses"] = int(self.state.get("browses", 0)) + 1
                    save_state(self.state_file, self.state)
                return {"ok": True, "items": items, "comments_today": self.state.get("comments", 0)}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "items": items}
            finally:
                try:
                    ctx.close()
                finally:
                    pw.stop()

    def _logged_in_quick(self) -> bool:
        """不做浏览器启动的轻量判断：有 profile 且 state 里记录过登录。"""
        return self.profile.is_dir() and bool(self.state.get("last_login_at"))

    def _post_comment(self, page, text: str) -> bool:
        text = (text or "").strip()[:35]
        if not text:
            return False
        try:
            box = page.query_selector("[contenteditable='true']")
            if box is None:
                return False
            box.click()
            page.keyboard.type(text, delay=60)
            time.sleep(0.8)
            page.keyboard.press("Enter")
            time.sleep(2.0)
            return True
        except Exception:
            return False


# ---------------------------------------------------------------- HTTP 服务


def make_handler(browser: DouyinBrowser, config: dict):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DFYDouyin/1.1"

        def log_message(self, fmt, *args):  # 静默
            return

        def _send(self, code: int, payload: dict):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/health"):
                return self._send(200, {
                    "ok": True,
                    "logged_in": browser._logged_in_quick(),
                    "comments_today": browser.state.get("comments", 0),
                    "date": browser.state.get("date"),
                })
            return self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = {}
            if length:
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    body = {}
            try:
                if self.path.startswith("/login"):
                    return self._send(200, browser.login(int(body.get("timeout", 180))))
                if self.path.startswith("/browse"):
                    count = int(body.get("count", config.get("videos_per_run", 3)))
                    dwell = (
                        int(body.get("dwell_min", config.get("dwell_min", 8))),
                        int(body.get("dwell_max", config.get("dwell_max", 20))),
                    )
                    result = browser.browse(
                        count=count,
                        dwell=dwell,
                        auto_comment=bool(body.get("auto_comment", config.get("auto_comment", False))),
                        max_daily_comments=int(body.get("max_daily_comments", config.get("max_daily_comments", 8))),
                        like=bool(body.get("like", config.get("like", True))),
                    )
                    return self._send(200, result)
                return self._send(404, {"ok": False, "error": "not found"})
            except Exception as exc:  # noqa: BLE001
                return self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                                        "trace": traceback.format_exc()[-500:]})

    return Handler


def selftest(install_dir: Path) -> int:
    profile, state_file, _ = paths(install_dir)
    print(f"install_dir = {install_dir}")
    print(f"profile     = {profile} (exists={profile.is_dir()})")
    print(f"state       = {state_file}")
    try:
        import playwright  # noqa: F401
        print("playwright  = OK")
    except ImportError:
        print("playwright  = MISSING -> python -m pip install playwright")
    for name, exe in (
        ("Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ):
        print(f"{name:<11} = {'FOUND' if Path(exe).is_file() else 'missing'}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="大肥鱼抖音浏览器代理")
    ap.add_argument("--install-dir", default=str(default_install_dir()))
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--port", type=int, default=7980)
    ap.add_argument("--login-timeout", type=int, default=180)
    ap.add_argument("--videos", type=int, default=3)
    ap.add_argument("--auto-comment", action="store_true")
    ap.add_argument("--max-daily-comments", type=int, default=8)
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()

    install_dir = Path(args.install_dir).expanduser().resolve()
    if args.selftest:
        sys.exit(selftest(install_dir))

    browser = DouyinBrowser(install_dir, headless=True)
    if args.login:
        result = browser.login(args.login_timeout)
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0 if result.get("ok") else 1)

    if args.serve:
        config = {
            "videos_per_run": args.videos,
            "auto_comment": bool(args.auto_comment),
            "max_daily_comments": args.max_daily_comments,
            "dwell_min": 8,
            "dwell_max": 20,
            "like": True,
        }
        server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(browser, config))
        print(f"[READY] http://127.0.0.1:{args.port} profile={browser.profile}")
        server.serve_forever()
    ap.print_help()


if __name__ == "__main__":
    main()
