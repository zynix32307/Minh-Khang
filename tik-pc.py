import os
import sys
import re
import time
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
from datetime import datetime, timezone

chars = " ➤ [«/»] >>>"

SITES = {
    "Luồng 1": {
        "followers": "https://tikfollowers.com/free-tiktok-followers",
        "likes": "https://tikfollowers.com/free-tiktok-like",
        "shares": "https://tikfollowers.com/free-tiktok-video-shares",
        "views": "https://tikfollowers.com/free-tiktok-video-views",
        "saves": "https://tikfollowers.com/free-tiktok-video-saves",
    },
    "Luồng 2": {
        "followers": "https://tikfames.com/free-tiktok-fans",
        "likes": "https://tikfames.com/free-tiktok-likes",
        "shares": "https://tikfames.com/free-tiktok-video-shares",
        "views": "https://tikfames.com/free-tiktok-video-views",
        "saves": "https://tikfames.com/free-tiktok-favorites",
    },
}

SERVICES = {
    "followers": {
        "label": "Followers", "mode": "username", "tool": "followers",
        "search_type": "getUserDetails", "process_type": "followers",
        "unit": "followers", "counter_title": "FOLLOWERS NHẬN ĐƯỢC",
    },
    "likes": {
        "label": "Likes", "mode": "video", "tool": "likes",
        "search_type": "videoDetails", "process_type": "like",
        "unit": "likes", "counter_title": "LIKES NHẬN ĐƯỢC",
    },
    "shares": {
        "label": "Shares", "mode": "video", "tool": "shares",
        "search_type": "videoDetails", "process_type": "video_shares",
        "unit": "shares", "counter_title": "SHARES NHẬN ĐƯỢC",
    },
    "views": {
        "label": "Views", "mode": "video", "tool": "views",
        "search_type": "videoDetails", "process_type": "video_views",
        "unit": "views", "counter_title": "VIEWS NHẬN ĐƯỢC",
    },
    "saves": {
        "label": "Saves", "mode": "video", "tool": "saves",
        "search_type": "videoDetails", "process_type": "video_saves",
        "unit": "saves", "counter_title": "SAVES NHẬN ĐƯỢC",
    },
}

TOOL_SCOPE = "tools"

try:
    from playwright.sync_api import sync_playwright
    PW_IMPORT_ERROR = None
except Exception as exc:
    sync_playwright = None
    PW_IMPORT_ERROR = exc


class StopRequested(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, wait=900, detail="HTTP 429"):
        super().__init__(detail)
        self.wait = max(60, min(7200, int(wait)))
        self.detail = detail


# Shared across both flow workers: the sites rate-limit by IP.
RATE_STATE = {"until": 0.0, "last_token": 0.0}
RATE_LOCK = threading.Lock()
TOKEN_MIN_GAP = 15.0

CHROME_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--mute-audio",
    "--disable-extensions",
    "--disable-default-apps",
    "--disable-sync",
    "--disable-translate",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--disable-features=Translate,BackForwardCache,AcceptCHFrame,"
    "MediaRouter,OptimizationHints,InterestFeedContentSuggestions,"
    "CalculateNativeWinOcclusion",
    "--metrics-recording-only",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=128",
    "--disk-cache-size=1",
    "--media-cache-size=1",
    "--aggressive-cache-discard",
    "--blink-settings=imagesEnabled=false",
    "--force-device-scale-factor=1",
]

BLOCK_RESOURCE_TYPES = {"image", "media", "font", "imageset"}
BLOCK_HOST_TOKENS = (
    "googlesyndication", "googletagmanager", "google-analytics",
    "doubleclick.net", "fundingchoicesmessages", "googleadservices",
    "pagead2.googlesyndication", "clarity.ms", "hotjar.com",
    "facebook.net", "connect.facebook",
)


def parse_time_value(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()
    ):
        try:
            number = float(value)
        except Exception:
            return None
        # Server may send: duration seconds, unix seconds, ms, or us.
        if number < 100000:
            return time.time() + number
        if number > 1e14:
            return number / 1e6
        if number > 1e11:
            return number / 1000.0
        return number
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            # Server timestamps without offset are local wall time.
            dt = dt.astimezone()
        return dt.timestamp()
    except Exception:
        return None


def _ipv4_resolver_rule():
    """Force buff sites onto IPv4; their IPv6 path answers HTTP 429."""
    import socket
    hosts = []
    for urls in SITES.values():
        for url in urls.values():
            host = url.split("://", 1)[-1].split("/", 1)[0]
            if host and host not in hosts:
                hosts.append(host)
    for host in ("www.tikfollowers.com", "www.tikfames.com"):
        if host not in hosts:
            hosts.append(host)
    rules = []
    for host in hosts:
        try:
            ips = sorted({
                info[4][0] for info in socket.getaddrinfo(
                    host, 443, socket.AF_INET, socket.SOCK_STREAM
                )
            })
        except Exception:
            ips = []
        if ips:
            rules.append(f"MAP {host} {ips[0]}")
    return ", ".join(rules)


class SiteClient:
    """One Chromium page per flow, reused for every selected service."""

    def __init__(self, stop_event, base_url):
        self.stop_event = stop_event
        self.base_url = base_url
        self._pw = sync_playwright().start()
        self.browser = None
        self.context = None
        self.page = None
        try:
            headless = os.environ.get("BOT_HEADLESS", "0") != "0"
            launch_args = list(CHROME_ARGS)
            resolver = _ipv4_resolver_rule()
            if resolver:
                launch_args.append("--host-resolver-rules=" + resolver)
                launch_args.append("--disable-features=DnsOverHttps")
            launch_kwargs = {"headless": headless, "args": launch_args}
            proxy = (os.environ.get("BOT_PROXY") or "").strip()
            if proxy:
                launch_kwargs["proxy"] = {"server": proxy}
            self.browser = self._pw.chromium.launch(**launch_kwargs)
            self.context = self.browser.new_context(
                viewport={"width": 900, "height": 640},
                locale="en-US",
                device_scale_factor=1,
                java_script_enabled=True,
            )

            block_types = (
                BLOCK_RESOURCE_TYPES
                if os.environ.get("BOT_BLOCK_IMAGES", "1") == "1"
                else set()
            )

            def _route(route):
                try:
                    url = route.request.url.lower()
                    if route.request.resource_type in block_types or any(
                        token in url for token in BLOCK_HOST_TOKENS
                    ):
                        route.abort()
                    else:
                        route.continue_()
                except Exception:
                    pass

            self.context.route("**/*", _route)
            self.context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            self.page = self.context.new_page()
            self.page.goto(self.base_url, wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(800)

            if self.stop_event.is_set():
                raise StopRequested()

            self.page.evaluate(
                """() => {
                    if (!window.__tsScriptLoaded) {
                        window.__tsScriptLoaded = true;
                        const s = document.createElement('script');
                        s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                        document.head.append(s);
                    }
                }"""
            )
            self.page.wait_for_function(
                "() => window.turnstile && window.turnstile.render",
                timeout=30000,
            )
        except Exception:
            self.close()
            raise

    def close(self):
        for obj in (self.context, self.browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        self.context = None
        self.browser = None
        self.page = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def _check_stop(self):
        if self.stop_event.is_set():
            raise StopRequested()

    def _request_token(self):
        self._check_stop()
        # One token request at a time across every flow; site limits by IP.
        with RATE_LOCK:
            now = time.monotonic()
            if now < RATE_STATE["until"]:
                wait = int(RATE_STATE["until"] - now)
                raise RateLimited(
                    wait=max(60, wait),
                    detail="Tạm nghỉ do bị giới hạn tần suất",
                )
            gap = TOKEN_MIN_GAP - (now - RATE_STATE["last_token"])
        if gap > 0:
            self.stop_event.wait(gap)
            self._check_stop()
        with RATE_LOCK:
            RATE_STATE["last_token"] = time.monotonic()
        try:
            data = self._fetch_token()
        except RateLimited as exc:
            with RATE_LOCK:
                RATE_STATE["until"] = time.monotonic() + exc.wait
            raise
        return data

    def _fetch_token(self):
        data = self.page.evaluate(
            """async (scope) => {
                const r = await fetch('/api/token?scope=' + encodeURIComponent(scope), {
                    credentials: 'same-origin', cache: 'no-store'
                });
                const j = await r.json().catch(() => ({}));
                return {ok: r.ok, status: r.status, token: j.token || null,
                        retry: r.headers.get('Retry-After'),
                        ra: r.headers.get('X-RateLimit-Reset'),
                        hc: r.headers.get('X-Human-Check'), data: j};
            }""",
            TOOL_SCOPE,
        )
        if data.get("status") in (429, 403):
            retry = data.get("retry") or data.get("ra")
            try:
                wait = float(retry) if retry else 900
            except Exception:
                wait = 900
            if wait < 100000 and wait > 7200:
                wait = 7200
            raise RateLimited(
                wait=wait,
                detail=f"Không lấy được request token (HTTP {data.get('status')})",
            )
        if not data["ok"] or not data["token"]:
            raise RuntimeError(f"Không lấy được request token (HTTP {data['status']})")
        if not data["hc"]:
            raise RuntimeError("Máy chủ không trả sitekey kiểm tra người dùng")
        return data["token"], data["hc"]

    def _solve_turnstile(self, sitekey):
        self._check_stop()
        self.page.evaluate(
            """(sitekey) => {
                const old = document.querySelector('#ts-widget');
                if (old) old.remove();
                document.body.insertAdjacentHTML(
                    'beforeend',
                    '<div id="ts-widget" style="position:fixed;bottom:10px;right:10px;z-index:99999"></div>'
                );
                window.__tsToken = null;
                window.__tsError = null;
                window.__tsWidget = window.turnstile.render('#ts-widget', {
                    sitekey: sitekey,
                    action: 'api',
                    callback: (t) => { window.__tsToken = t; },
                    'error-callback': (e) => { window.__tsError = String(e); },
                    'expired-callback': () => { window.__tsToken = null; }
                });
            }""",
            sitekey,
        )
        deadline = time.time() + 45
        while time.time() < deadline:
            self._check_stop()
            self.page.wait_for_timeout(500)
            state = self.page.evaluate(
                "() => ({token: window.__tsToken, error: window.__tsError})"
            )
            if state["token"]:
                return state["token"]
            if state["error"]:
                raise RuntimeError(f"Kiểm tra Cloudflare thất bại: {state['error']}")
        raise RuntimeError("Hết thời gian chờ xác minh Cloudflare Turnstile")

    def _api(self, path, body, progress=None):
        progress = progress or (lambda _msg: None)
        progress("Đang lấy request token...")
        request_token, sitekey = self._request_token()
        progress("Đang xác minh Cloudflare Turnstile...")
        human_token = self._solve_turnstile(sitekey)
        progress("Đang gửi yêu cầu tới máy chủ...")
        result = self.page.evaluate(
            """async ({path, body, requestToken, humanToken}) => {
                const r = await fetch(path, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'content-type': 'application/json',
                        'x-requested-with': 'XMLHttpRequest',
                        'X-Request-Token': requestToken,
                        'X-Human-Check': humanToken
                    },
                    body: JSON.stringify(body)
                });
                const text = await r.text();
                let data = null;
                try { data = text ? JSON.parse(text) : null; } catch (_) { data = null; }
                return {status: r.status, data: data, raw: text.slice(0, 1000),
                        retry: r.headers.get('Retry-After')};
            }""",
            {
                "path": path,
                "body": body,
                "requestToken": request_token,
                "humanToken": human_token,
            },
        )
        if result["status"] == 429:
            try:
                wait = float(result.get("retry") or 900)
            except Exception:
                wait = 900
            exc = RateLimited(
                wait=wait, detail="Máy chủ giới hạn tần suất (HTTP 429)"
            )
            with RATE_LOCK:
                RATE_STATE["until"] = max(
                    RATE_STATE["until"], time.monotonic() + exc.wait
                )
            raise exc
        return result["status"], result["data"], result["raw"]

    @staticmethod
    def _error_text(status, data, raw):
        if isinstance(data, dict):
            msg = data.get("message") or data.get("code") or ""
            code = data.get("code")
            if code and code not in msg:
                return f"HTTP {status} [{code}] {msg}".strip()
            if msg:
                return f"HTTP {status}: {msg}"
        return f"HTTP {status}: {raw or 'không có phản hồi'}"

    def process_once(self, service_key, target, progress=None):
        try:
            return self._process_once(service_key, target, progress)
        except RateLimited as exc:
            return {
                "kind": "cooldown",
                "wait": exc.wait,
                "message": f"{exc.detail}; nghỉ {exc.wait}s để tránh bị chặn",
            }

    def _process_once(self, service_key, target, progress=None):
        progress = progress or (lambda _msg: None)
        info = SERVICES[service_key]
        label = info["label"]
        mode = info["mode"]
        tool = info["tool"]
        search_type = info["search_type"]
        process_type = info["process_type"]
        unit = info["unit"]
        display = f"@{target}" if mode == "username" else target

        progress(f"Đang tìm kiếm {display}...")
        status, data, raw = self._api(
            "/api/search",
            {"input": target, "type": search_type, "tool": tool},
            progress=progress,
        )
        required = "user_id" if mode == "username" else "aweme_id"
        if (
            status != 200
            or not isinstance(data, dict)
            or not data.get(required)
        ):
            noun = "tài khoản" if mode == "username" else "video"
            code = data.get("code") if isinstance(data, dict) else None
            not_found = (
                (status == 200 and isinstance(data, dict) and not data.get(required))
                or status in (400, 404)
                or code in ("not_found", "invalid_input")
            )
            if not_found:
                message = (
                    f"Không tìm thấy {noun} {display} "
                    f"({self._error_text(status, data, raw)})"
                )
            else:
                message = (
                    f"Lỗi {label} cho {display}: "
                    f"{self._error_text(status, data, raw)}"
                )
            return {"kind": "error", "message": message}

        payload = {"type": process_type}
        if data.get("username"):
            payload["username"] = str(data["username"])
        if data.get("user_id"):
            payload["user_id"] = str(data["user_id"])
        if data.get("aweme_id"):
            payload["aweme_id"] = str(data["aweme_id"])

        progress(f"Đã tìm thấy {display}, đang gửi yêu cầu buff...")
        status, done, raw = self._api("/api/process", payload, progress=progress)

        if status == 200 and isinstance(done, dict) and done.get("status") == "success":
            delivery = done.get("delivery") or {}
            server_target = delivery.get("target") or ""
            if mode == "username":
                default_target = f"@{data.get('username') or target}"
                final_target = (
                    server_target
                    if server_target.startswith("@") and len(server_target) > 1
                    else default_target
                )
            else:
                final_target = display
            return {
                "kind": "success",
                "target": final_target,
                "amount": delivery.get("amount"),
                "unit": delivery.get("unit") or unit,
                "next_at": parse_time_value(done.get("next_at")),
            }

        code = done.get("code") if isinstance(done, dict) else None
        if status == 429 or code == "cooldown":
            retry_at = parse_time_value(done.get("retry_at")) if isinstance(done, dict) else None
            if retry_at is None and isinstance(done, dict):
                retry_at = parse_time_value(done.get("next_at"))
            wait = max(1, int(retry_at - time.time())) if retry_at else 900
            daily = done.get("daily_limit") if isinstance(done, dict) else None
            if daily is not None and retry_at is None:
                wait = 3600
            return {
                "kind": "cooldown",
                "wait": min(wait, 3600),
                "message": self._error_text(status, done, raw),
            }

        return {
            "kind": "error",
            "message": f"Lỗi cho {display}: "
                       f"{self._error_text(status, done, raw)}",
        }


class BuffWorker(threading.Thread):
    """One worker per flow; one browser page rotates all selected services."""

    def __init__(self, site_name, base_url, service_targets,
                 stop_event, out_queue):
        super().__init__(daemon=True)
        self.site_name = site_name
        self.base_url = base_url
        self.service_targets = service_targets
        self.service_keys = list(service_targets.keys())
        self.stop_event = stop_event
        self.out_queue = out_queue

    def emit(self, kind, *payload):
        self.out_queue.put((kind, *payload))

    def log(self, text, tag="info", service_key=None):
        if service_key is None:
            prefix = f"[{self.site_name}]"
        else:
            prefix = f"[{self.site_name} • {SERVICES[service_key]['label']}]"
        self.emit("log", f"{prefix} {text}", tag)

    def set_status(self, service_key, text):
        self.emit("status", self.site_name, service_key, text)

    @staticmethod
    def _display(service_key, target):
        mode = SERVICES[service_key]["mode"]
        return f"@{target}" if mode == "username" else target

    def wait_seconds(self, seconds, service_key):
        remaining = max(0, int(seconds))
        last = None
        while remaining > 0 and not self.stop_event.is_set():
            if remaining != last:
                self.set_status(
                    service_key, f"Chờ cooldown: {remaining} giây"
                )
                last = remaining
            self.stop_event.wait(1)
            remaining -= 1

    def run(self):
        bot = None
        try:
            for service_key in self.service_keys:
                self.set_status(service_key, "Đang khởi động trình duyệt...")
            self.log("Đang khởi động trình duyệt...", "info")
            bot = SiteClient(self.stop_event, self.base_url)
            self.log("Trình duyệt sẵn sàng, bắt đầu chạy liên tục.", "success")
            for service_key in self.service_keys:
                self.set_status(service_key, "Sẵn sàng")

            tasks = [
                (service_key, target)
                for service_key in self.service_keys
                for target in self.service_targets[service_key]
            ]
            if not tasks:
                return
            cooldowns = {}

            while not self.stop_event.is_set():
                now = time.time()
                eligible = [
                    (service_key, target)
                    for service_key, target in tasks
                    if cooldowns.get((service_key, target), 0) <= now
                ]

                if not eligible:
                    wake_key = min(cooldowns, key=cooldowns.get)
                    wake = cooldowns[wake_key]
                    self.wait_seconds(max(1, wake - now), wake_key[0])
                    continue

                for service_key, target in eligible:
                    if self.stop_event.is_set():
                        break
                    display = self._display(service_key, target)
                    self.set_status(service_key, f"Đang buff {display}...")
                    self.log(f"Bắt đầu buff {display}", "info", service_key)
                    try:
                        result = bot.process_once(
                            service_key, target,
                            progress=lambda msg, s=service_key: self.log(
                                msg, "info", s
                            ),
                        )
                    except StopRequested:
                        raise
                    except Exception as exc:
                        self.log(
                            f"Lỗi {display}: {exc}", "error", service_key
                        )
                        self.set_status(service_key, f"Lỗi {display}")
                        cooldowns[(service_key, target)] = time.time() + 5
                        continue

                    kind = result.get("kind")
                    if kind == "success":
                        amount = result.get("amount")
                        result_target = result.get("target") or display
                        unit = result.get("unit") or SERVICES[service_key]["unit"]
                        extra = (
                            f" (+{amount} {unit})"
                            if amount is not None else ""
                        )
                        self.log(
                            f"Thành công {result_target}{extra}",
                            "success", service_key,
                        )
                        self.emit("count", amount or 0, service_key)
                        if amount is not None:
                            self.set_status(
                                service_key, f"Thành công +{amount} {unit}"
                            )
                        else:
                            self.set_status(service_key, "Thành công")
                        now_done = time.time()
                        next_at = result.get("next_at")
                        if (
                            not isinstance(next_at, (int, float))
                            or next_at <= now_done
                        ):
                            next_at = now_done + 900
                        # A clock/format mismatch must not freeze or hammer the queue.
                        next_at = min(next_at, now_done + 3600)
                        cooldowns[(service_key, target)] = next_at
                    elif kind == "cooldown":
                        wait = result.get("wait") or 900
                        cooldowns[(service_key, target)] = time.time() + wait
                        self.log(
                            f"{display} cooldown {wait} giây "
                            f"({result.get('message', '')})",
                            "warn", service_key,
                        )
                        self.set_status(
                            service_key, f"Cooldown {wait} giây"
                        )
                    else:
                        self.log(
                            result.get("message", f"Lỗi {display}"),
                            "error", service_key,
                        )
                        self.set_status(service_key, f"Lỗi {display}")
                        cooldowns[(service_key, target)] = time.time() + 5

                if not self.stop_event.is_set():
                    self.stop_event.wait(1)

        except StopRequested:
            pass
        except Exception as exc:
            self.log(f"Lỗi hệ thống: {exc}", "error")
        finally:
            if bot is not None:
                try:
                    bot.close()
                except Exception:
                    pass
            for service_key in self.service_keys:
                self.emit("done", self.site_name, service_key)


def rounded_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    points = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, splinesteps=36, **kwargs)


def hex_color(c1, c2, t):
    c1 = c1.lstrip("#")
    c2 = c2.lstrip("#")
    r1, g1, b1 = int(c1[0:2], 16), int(c1[2:4], 16), int(c1[4:6], 16)
    r2, g2, b2 = int(c2[0:2], 16), int(c2[2:4], 16), int(c2[4:6], 16)
    r = int(r1 + (r2 - r1) * t)
    g = int(g1 + (g2 - g1) * t)
    b = int(b1 + (b2 - b1) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


class RoundedButton(tk.Canvas):
    def __init__(self, parent, text, command, width=160, height=44,
                 fill="#0EA5E9", hover="#38BDF8", disabled_fill="#1F2937",
                 fg="#FFFFFF", disabled_fg="#64748B", parent_bg="#0A0E1A"):
        super().__init__(parent, width=width, height=height, bg=parent_bg,
                         highlightthickness=0, cursor="hand2")
        self._text = text
        self._command = command
        self._width = width
        self._height = height
        self._fill = fill
        self._hover = hover
        self._disabled_fill = disabled_fill
        self._fg = fg
        self._disabled_fg = disabled_fg
        self._enabled = True
        self._hovering = False

        self._shape = None
        self._label = None
        self._draw()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def _draw(self):
        self.delete("all")
        if self._enabled:
            fill = self._hover if self._hovering else self._fill
            fg = self._fg
        else:
            fill = self._disabled_fill
            fg = self._disabled_fg
        self._shape = rounded_rect(
            self, 1, 1, self._width - 1, self._height - 1,
            self._height // 2, fill=fill, outline=""
        )
        self._label = self.create_text(
            self._width // 2, self._height // 2, text=self._text,
            fill=fg, font=("Segoe UI", 10, "bold")
        )

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.configure(cursor="hand2" if self._enabled else "arrow")
        self._draw()

    def _on_enter(self, _event):
        if self._enabled:
            self._hovering = True
            self._draw()

    def _on_leave(self, _event):
        self._hovering = False
        self._draw()

    def _on_click(self, _event):
        if self._enabled and callable(self._command):
            self._command()


class CheckChip(tk.Canvas):
    def __init__(self, parent, text, command, parent_bg="#101827"):
        self._text = text
        self._command = command
        self._width = 62 + 7 * len(text)
        self._height = 34
        super().__init__(parent, width=self._width, height=self._height,
                         bg=parent_bg, highlightthickness=0, cursor="hand2")
        self._checked = False
        self._enabled = True
        self._hovering = False
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._draw()

    @property
    def checked(self):
        return self._checked

    def set_checked(self, checked):
        self._checked = bool(checked)
        self._draw()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.configure(cursor="hand2" if self._enabled else "arrow")
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h = self._width, self._height
        if not self._enabled:
            fill, outline, fg, box_fill, box_outline = (
                "#0D1524", "#162035", "#475569", "#0D1524", "#1E2A44"
            )
        elif self._checked:
            fill, outline, fg = "#0C2A3F", "#38BDF8", "#E0F2FE"
            box_fill, box_outline = "#0EA5E9", "#7DD3FC"
        elif self._hovering:
            fill, outline, fg = "#162035", "#334155", "#CBD5E1"
            box_fill, box_outline = "#0B1220", "#64748B"
        else:
            fill, outline, fg = "#111C2F", "#1E2A44", "#94A3B8"
            box_fill, box_outline = "#0B1220", "#475569"
        rounded_rect(self, 1, 1, w - 1, h - 1, h // 2,
                     fill=fill, outline=outline, width=1)
        bx, by, bs = 13, (h - 15) // 2, 15
        rounded_rect(self, bx, by, bx + bs, by + bs, 4,
                     fill=box_fill, outline=box_outline, width=1)
        if self._checked:
            self.create_line(
                bx + 3, by + 8, bx + 6, by + 11, bx + 12, by + 4,
                fill="#FFFFFF", width=2, capstyle="round", joinstyle="round"
            )
        self.create_text(
            bx + bs + 7, h // 2, text=self._text, anchor="w", fill=fg,
            font=("Segoe UI", 9, "bold")
        )

    def _on_enter(self, _event):
        if self._enabled:
            self._hovering = True
            self._draw()

    def _on_leave(self, _event):
        self._hovering = False
        self._draw()

    def _on_click(self, _event):
        if self._enabled and callable(self._command):
            self._command()


class TikFollowersGUI:
    BG = "#080C16"
    PANEL = "#101827"
    PANEL_LIGHT = "#162035"
    BORDER = "#1E2A44"
    FG = "#F1F5F9"
    MUTED = "#94A3B8"
    ACCENT = "#38BDF8"
    VIOLET = "#8B5CF6"
    SUCCESS = "#34D399"
    WARN = "#FBBF24"
    ERROR = "#F87171"

    def __init__(self, root):
        self.root = root
        self.root.title("BUFF TIKTOK - TPC")
        self.root.geometry("940x900")
        self.root.minsize(880, 820)
        self.root.configure(bg=self.BG)

        self.stop_event = None
        self.workers = {}
        self.worker_services = {}
        self.out_queue = queue.Queue()
        self._header_width = 940
        self.site_status_vars = {}
        self.site_dots = {}
        self.service_chips = {}
        self.total_runs = 0
        self.total_amount = 0

        self._build_ui()
        self._update_input_states()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll_queue)

    def _build_ui(self):
        self.header = tk.Canvas(
            self.root, height=108, bg=self.BG, highlightthickness=0
        )
        self.header.pack(fill="x")
        self.header.bind("<Configure>", self._on_header_configure)

        content = tk.Frame(self.root, bg=self.BG)
        content.pack(fill="both", expand=True, padx=24, pady=(14, 8))

        input_card = tk.Frame(
            content, bg=self.PANEL, highlightbackground=self.BORDER,
            highlightthickness=1
        )
        input_card.pack(fill="x")
        tk.Label(
            input_card, text="DỊCH VỤ  (tích chọn một hoặc nhiều)",
            bg=self.PANEL, fg=self.MUTED, font=("Segoe UI", 9, "bold")
        ).pack(anchor="w", padx=16, pady=(12, 6))
        chips = tk.Frame(input_card, bg=self.PANEL)
        chips.pack(fill="x", padx=16, pady=(0, 10))
        for service_key, info in SERVICES.items():
            chip = CheckChip(
                chips, info["label"],
                command=lambda k=service_key: self.toggle_service(k),
                parent_bg=self.PANEL,
            )
            chip.pack(side="left", padx=(0, 8))
            self.service_chips[service_key] = chip
        self.service_chips["followers"].set_checked(True)

        fields = tk.Frame(input_card, bg=self.PANEL)
        fields.pack(fill="x", padx=16, pady=(0, 12))
        left = tk.Frame(fields, bg=self.PANEL)
        left.pack(side="left", fill="x", expand=True, padx=(0, 8))
        right = tk.Frame(fields, bg=self.PANEL)
        right.pack(side="left", fill="x", expand=True, padx=(8, 0))

        tk.Label(
            left, text="USERNAME TIKTOK", bg=self.PANEL, fg=self.MUTED,
            font=("Segoe UI", 9, "bold")
        ).pack(anchor="w")
        tk.Label(
            left, text="Dùng cho Followers • cách nhau bằng dấu phẩy (không cần @)",
            bg=self.PANEL, fg="#64748B", font=("Segoe UI", 8)
        ).pack(anchor="w", pady=(0, 4))
        self.username_var = tk.StringVar(value="trinhchienne")
        self.username_entry = tk.Entry(
            left, textvariable=self.username_var, bg="#0B1220", fg=self.FG,
            insertbackground=self.ACCENT, relief="flat", font=("Segoe UI", 11),
            highlightthickness=1, highlightbackground=self.BORDER,
            highlightcolor=self.ACCENT, disabledbackground="#0A0F18",
            disabledforeground="#475569"
        )
        self.username_entry.pack(fill="x", ipady=7)

        tk.Label(
            right, text="LINK VIDEO TIKTOK", bg=self.PANEL, fg=self.MUTED,
            font=("Segoe UI", 9, "bold")
        ).pack(anchor="w")
        tk.Label(
            right, text="Dùng cho Likes / Shares / Views / Saves • cách nhau bằng dấu phẩy",
            bg=self.PANEL, fg="#64748B", font=("Segoe UI", 8)
        ).pack(anchor="w", pady=(0, 4))
        self.video_var = tk.StringVar(value="")
        self.video_entry = tk.Entry(
            right, textvariable=self.video_var, bg="#0B1220", fg=self.FG,
            insertbackground=self.ACCENT, relief="flat", font=("Segoe UI", 11),
            highlightthickness=1, highlightbackground=self.BORDER,
            highlightcolor=self.ACCENT, disabledbackground="#0A0F18",
            disabledforeground="#475569"
        )
        self.video_entry.pack(fill="x", ipady=7)

        actions = tk.Frame(content, bg=self.BG)
        actions.pack(fill="x", pady=(14, 12))
        self.start_btn = RoundedButton(
            actions, "BẮT ĐẦU", self.start, width=168, height=44,
            fill="#0EA5E9", hover="#38BDF8", parent_bg=self.BG
        )
        self.start_btn.pack(side="left")
        self.stop_btn = RoundedButton(
            actions, "DỪNG", self.stop, width=128, height=44,
            fill="#1E293B", hover="#334155", parent_bg=self.BG
        )
        self.stop_btn.pack(side="left", padx=(10, 0))
        self.stop_btn.set_enabled(False)

        tk.Label(
            actions, text="2 luồng song song  •  Nhiều dịch vụ cùng lúc  •  Tự động lặp",
            bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)
        ).pack(side="right")

        stats_row = tk.Frame(content, bg=self.BG)
        stats_row.pack(fill="x", pady=(0, 12))

        self.total_runs_var = tk.StringVar(value="0")
        self.total_amount_var = tk.StringVar(value="0")
        runs_card = self._make_stat_card(
            stats_row, "TỔNG ĐÃ BUFF", self.total_runs_var, self.SUCCESS
        )
        runs_card.pack(side="left", fill="both", expand=True, padx=(0, 8))
        amount_card = self._make_stat_card(
            stats_row, "TỔNG LƯỢT NHẬN ĐƯỢC", self.total_amount_var, self.ACCENT
        )
        amount_card.pack(side="left", fill="both", expand=True, padx=(8, 0))

        status_card = tk.Frame(
            content, bg=self.PANEL, highlightbackground=self.BORDER,
            highlightthickness=1
        )
        status_card.pack(fill="x", pady=(0, 12))
        tk.Label(
            status_card, text="TRẠNG THÁI HỆ THỐNG", bg=self.PANEL,
            fg=self.MUTED, font=("Segoe UI", 9, "bold")
        ).pack(anchor="w", padx=16, pady=(10, 4))
        cols = tk.Frame(status_card, bg=self.PANEL)
        cols.pack(fill="x", padx=16, pady=(0, 10))
        cols.columnconfigure(0, weight=1)
        cols.columnconfigure(1, weight=1)
        for idx, site_name in enumerate(SITES):
            col = tk.Frame(cols, bg=self.PANEL)
            col.grid(row=0, column=idx, sticky="nsew",
                     padx=(0, 14) if idx == 0 else (14, 0))
            tk.Label(
                col, text=site_name.upper(), bg=self.PANEL, fg=self.ACCENT,
                font=("Segoe UI", 9, "bold")
            ).pack(anchor="w", pady=(0, 4))
            for service_key, info in SERVICES.items():
                row = tk.Frame(col, bg=self.PANEL)
                row.pack(fill="x", pady=2)
                dot = tk.Canvas(row, width=10, height=10, bg=self.PANEL,
                                highlightthickness=0)
                dot.pack(side="left", padx=(0, 6))
                dot_id = dot.create_oval(1, 1, 9, 9, fill=self.MUTED, outline="")
                tk.Label(
                    row, text=info["label"], bg=self.PANEL, fg="#64748B",
                    width=9, anchor="w", font=("Segoe UI", 8, "bold")
                ).pack(side="left")
                var = tk.StringVar(value="Chưa chạy")
                tk.Label(
                    row, textvariable=var, bg=self.PANEL, fg=self.FG,
                    anchor="w", font=("Segoe UI", 9, "bold")
                ).pack(side="left", fill="x", expand=True)
                key = (site_name, service_key)
                self.site_status_vars[key] = var
                self.site_dots[key] = (dot, dot_id)

        log_card = tk.Frame(
            content, bg=self.PANEL, highlightbackground=self.BORDER,
            highlightthickness=1
        )
        log_card.pack(fill="both", expand=True)

        log_head = tk.Frame(log_card, bg=self.PANEL)
        log_head.pack(fill="x", padx=14, pady=(10, 0))
        tk.Label(
            log_head, text="NHẬT KÝ HOẠT ĐỘNG", bg=self.PANEL, fg=self.MUTED,
            font=("Segoe UI", 9, "bold")
        ).pack(side="left")
        tk.Label(
            log_head, text="LIVE", bg="#052E2B", fg=self.SUCCESS,
            font=("Consolas", 8, "bold"), padx=8, pady=2
        ).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            log_card, bg="#060A12", fg="#E2E8F0", relief="flat", wrap="word",
            font=("Consolas", 10), state="disabled", padx=12, pady=10,
            insertbackground=self.FG
        )
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(8, 10))
        self.log_box.tag_config("success", foreground=self.SUCCESS)
        self.log_box.tag_config("error", foreground=self.ERROR)
        self.log_box.tag_config("warn", foreground=self.WARN)
        self.log_box.tag_config("info", foreground="#E2E8F0")

        footer = tk.Label(
            self.root, text="Owner: TPC  •  TikTok Booster Engine",
            bg=self.BG, fg="#475569", font=("Segoe UI", 8)
        )
        footer.pack(pady=(0, 8))

    def _make_stat_card(self, parent, title, value_var, accent):
        card = tk.Frame(
            parent, bg=self.PANEL, highlightbackground=self.BORDER,
            highlightthickness=1
        )
        bar = tk.Frame(card, bg=accent, width=5)
        bar.pack(side="left", fill="y")
        inner = tk.Frame(card, bg=self.PANEL)
        inner.pack(side="left", fill="both", expand=True, padx=16, pady=12)
        tk.Label(
            inner, text=title, bg=self.PANEL, fg=self.MUTED,
            font=("Segoe UI", 8, "bold")
        ).pack(anchor="w")
        tk.Label(
            inner, textvariable=value_var, bg=self.PANEL, fg=accent,
            font=("Segoe UI", 28, "bold")
        ).pack(anchor="w")
        return card

    def _on_header_configure(self, event):
        self._header_width = max(1, event.width)
        self._draw_header()

    def _draw_header(self):
        c = self.header
        w = self._header_width
        h = 108
        c.delete("all")

        left = "#0369A1"
        mid = "#2563EB"
        right = "#7C3AED"
        step = 2
        for x in range(0, w, step):
            t = x / max(1, w - 1)
            if t < 0.5:
                color = hex_color(left, mid, t * 2)
            else:
                color = hex_color(mid, right, (t - 0.5) * 2)
            c.create_rectangle(x, 0, x + step, h, fill=color, outline=color)

        c.create_rectangle(0, h - 3, w, h, fill="#0B1220", outline="")
        c.create_text(
            26, 38, text="TIKTOK BOOSTER", anchor="w", fill="#FFFFFF",
            font=("Segoe UI", 19, "bold")
        )
        c.create_text(
            26, 68, text="TPC  •  2 LUỒNG SONG SONG  •  CHẠY NHIỀU DỊCH VỤ",
            anchor="w", fill="#DBEAFE", font=("Segoe UI", 9)
        )

        badge_w, badge_h = 104, 46
        x2 = w - 26
        x1 = x2 - badge_w
        y1 = (h - badge_h) // 2 - 1
        y2 = y1 + badge_h
        rounded_rect(c, x1, y1, x2, y2, 14, fill="#FFFFFF", outline="")
        c.create_text(
            (x1 + x2) // 2, y1 + 14, text="OWNER", fill="#64748B",
            font=("Segoe UI", 7, "bold")
        )
        c.create_text(
            (x1 + x2) // 2, y1 + 31, text="TPC", fill="#0F172A",
            font=("Segoe UI", 12, "bold")
        )

    @staticmethod
    def _sanitize_text(text):
        for old, new in (
            ("tikfollowers.com", "hệ thống 1"),
            ("tikfames.com", "hệ thống 2"),
            ("TikFollowers", "Luồng 1"),
            ("TikFames", "Luồng 2"),
        ):
            text = text.replace(old, new)
        return text

    def append_log(self, text, tag="info"):
        text = self._sanitize_text(text)
        stamp = time.strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{stamp}]  {text}\n", tag)
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def refresh_stats(self):
        self.total_runs_var.set(str(self.total_runs))
        self.total_amount_var.set(str(self.total_amount))

    def _any_running(self):
        return any(
            w is not None and w.is_alive() for w in self.workers.values()
        )

    def _video_service_selected(self):
        return any(
            self.service_chips[key].checked
            for key, info in SERVICES.items() if info["mode"] == "video"
        )

    def toggle_service(self, service_key):
        if self._any_running():
            return
        chip = self.service_chips[service_key]
        chip.set_checked(not chip.checked)
        self._update_input_states()

    def _update_input_states(self):
        running = self._any_running()
        if running:
            self.username_entry.configure(state="disabled")
            self.video_entry.configure(state="disabled")
            return
        followers_on = self.service_chips["followers"].checked
        video_on = self._video_service_selected()
        self.username_entry.configure(
            state="normal" if followers_on else "disabled"
        )
        self.video_entry.configure(
            state="normal" if video_on else "disabled"
        )

    def selected_services(self):
        return [
            key for key in SERVICES if self.service_chips[key].checked
        ]

    def parse_targets(self, mode):
        raw = self.username_var.get() if mode == "username" else self.video_var.get()
        result = []
        for item in re.split(r"[,\s]+", raw.strip()):
            name = item.strip()
            if mode == "username":
                name = name.lstrip("@").strip()
            if name and name not in result:
                result.append(name)
        return result

    def start(self):
        if self._any_running():
            return
        if sync_playwright is None:
            messagebox.showerror(
                "Thiếu playwright",
                "Chưa cài playwright.\n\nChạy:\n"
                "pip install playwright\nplaywright install chromium",
            )
            return
        selected = self.selected_services()
        if not selected:
            messagebox.showwarning(
                "Thiếu dịch vụ", "Tích chọn ít nhất một dịch vụ."
            )
            return

        need_username = "followers" in selected
        need_video = any(
            SERVICES[key]["mode"] == "video" for key in selected
        )
        username_targets = self.parse_targets("username") if need_username else []
        video_targets = self.parse_targets("video") if need_video else []
        if need_username and not username_targets:
            messagebox.showwarning(
                "Thiếu username",
                "Nhập ít nhất một username TikTok cho dịch vụ Followers."
            )
            return
        if need_video and not video_targets:
            messagebox.showwarning(
                "Thiếu link video",
                "Nhập ít nhất một link video TikTok cho dịch vụ đã chọn."
            )
            return

        self.stop_event = threading.Event()
        self.out_queue = queue.Queue()
        self.workers = {}

        for site_name in SITES:
            for service_key in SERVICES:
                key = (site_name, service_key)
                if service_key in selected:
                    self.site_status_vars[key].set("Đang khởi động...")
                    self._set_status_color(key, self.WARN)
                else:
                    self.site_status_vars[key].set("Tắt")
                    self._set_status_color(key, self.MUTED)

        service_targets = {}
        for service_key in selected:
            info = SERVICES[service_key]
            service_targets[service_key] = (
                username_targets
                if info["mode"] == "username" else video_targets
            )
        for site_name, site_urls in SITES.items():
            entry_url = site_urls[selected[0]]
            worker = BuffWorker(
                site_name, entry_url, service_targets,
                self.stop_event, self.out_queue
            )
            self.workers[site_name] = worker
            self.worker_services[site_name] = list(selected)
            worker.start()

        self.start_btn.set_enabled(False)
        self.stop_btn.set_enabled(True)
        self.username_entry.configure(state="disabled")
        self.video_entry.configure(state="disabled")
        for chip in self.service_chips.values():
            chip.set_enabled(False)

        labels = ", ".join(SERVICES[key]["label"] for key in selected)
        target_parts = []
        if username_targets:
            target_parts.append(
                "username: " + ", ".join(f"@{u}" for u in username_targets)
            )
        if video_targets:
            target_parts.append(f"{len(video_targets)} link video")
        self.append_log(
            f"Bắt đầu [{labels}] trên 2 luồng song song — "
            + "; ".join(target_parts),
            "info",
        )

    def _set_status_color(self, key, color):
        dot, dot_id = self.site_dots[key]
        dot.itemconfigure(dot_id, fill=color)

    def stop(self):
        if self.stop_event is not None:
            self.stop_event.set()
            self.stop_btn.set_enabled(False)
            for site_name, worker in self.workers.items():
                if worker is not None and worker.is_alive():
                    for service_key in self.worker_services.get(site_name, []):
                        key = (site_name, service_key)
                        self.site_status_vars[key].set("Đang dừng...")
                        self._set_status_color(key, self.WARN)

    @staticmethod
    def _short_status(text, limit=36):
        text = text.strip()
        if len(text) <= limit:
            return text
        return text[:limit - 1] + "…"

    def poll_queue(self):
        try:
            while True:
                kind, *payload = self.out_queue.get_nowait()
                if kind == "log":
                    text, tag = payload
                    self.append_log(text, tag)
                elif kind == "status":
                    site_name, service_key, text = payload
                    key = (site_name, service_key)
                    if key in self.site_status_vars:
                        self.site_status_vars[key].set(
                            self._short_status(text)
                        )
                        low = text.lower()
                        if "chờ" in low or "cooldown" in low or "khởi động" in low:
                            color = self.WARN
                        elif "dừng" in low or "kết thúc" in low:
                            color = self.MUTED
                        elif "buff " in low:
                            color = self.ACCENT
                        else:
                            color = self.SUCCESS
                        self._set_status_color(key, color)
                elif kind == "count":
                    amount = payload[0] or 0
                    self.total_runs += 1
                    self.total_amount += amount
                    self.refresh_stats()
                elif kind == "done":
                    site_name, service_key = payload[0], payload[1]
                    key = (site_name, service_key)
                    if self.stop_event is not None and self.stop_event.is_set():
                        self.site_status_vars[key].set("Đã dừng")
                    else:
                        self.site_status_vars[key].set("Đã kết thúc")
                    self._set_status_color(key, self.MUTED)
        except queue.Empty:
            pass

        for site_name, worker in list(self.workers.items()):
            if worker is not None and not worker.is_alive():
                self.workers[site_name] = None
        if (
            self.workers
            and not self._any_running()
            and not self.start_btn._enabled
        ):
            self.start_btn.set_enabled(True)
            self.stop_btn.set_enabled(False)
            for chip in self.service_chips.values():
                chip.set_enabled(True)
            self._update_input_states()

        self.root.after(100, self.poll_queue)

    def on_close(self):
        if self.stop_event is not None:
            self.stop_event.set()
        self.root.destroy()


def main():
    root = tk.Tk()
    app = TikFollowersGUI(root)
    if sync_playwright is None:
        app.append_log(
            f"Thiếu playwright ({PW_IMPORT_ERROR}). Cài: pip install playwright && playwright install chromium",
            "error",
        )
    root.mainloop()


if __name__ == "__main__":
    main()
