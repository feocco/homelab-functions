import asyncio
import base64
import itertools
import json
import os
import shutil
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
import pytest
from aiohttp import web
from homelab.server import Config, create_app

CHROME = (
    shutil.which("google-chrome")
    or shutil.which("google-chrome-stable")
    or shutil.which("chromium")
)
pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

PAGE = """<!doctype html>
<html data-item-id="article-9">
<head>
  <meta charset="utf-8">
  <title>Reader fixture</title>
  <style>
    body { margin: 0; font: 18px/1.5 Georgia, serif; background: #f4f1ea; color: #222; }
    article { max-width: 40rem; margin: 3rem auto; padding: 0 1.5rem; }
    button { font-size: 80px !important; background: red !important; }
  </style>
</head>
<body>
  <article>
    <h1>Morning dispatch</h1>
    <p>The button should sit in the corner and leave this article alone.</p>
  </article>
  <script>
    window.__captures = [];
    window.__status = 201;
    window.fetch = async function (url, options) {
      window.__captures.push({
        url: url,
        method: options.method,
        credentials: options.credentials,
        headers: options.headers,
        body: options.body
      });
      const status = window.__status;
      if (status === 0) throw new Error("offline");
      return { ok: status >= 200 && status < 300, status: status, json: async () => ({status: "recorded"}) };
    };
  </script>
  <script src="__WIDGET__" data-service="reader" data-surface="article" data-app-commit="abc1234" data-app-version="1.4.0"></script>
  <script>
    const host = document.querySelector("[data-homelab-feedback]");
    const shadow = host.shadowRoot;
    const toggle = shadow.querySelector("[data-toggle]");
    const panel = shadow.querySelector("[data-panel]");
    const area = shadow.querySelector("textarea");
    const form = shadow.querySelector("form");
    function snapshot(label) {
      const box = toggle.getBoundingClientRect();
      return {
        label: label,
        collapsed: panel.hidden,
        expanded: toggle.getAttribute("aria-expanded"),
        fontSize: getComputedStyle(toggle).fontSize,
        labelled: shadow.querySelector("label").htmlFor === area.id,
        corner: box.right > window.innerWidth - 80 && box.bottom > window.innerHeight - 80,
        reader: homelabFeedback.hostAllowed("reader.home.feocco.com"),
        evil: homelabFeedback.hostAllowed("evil.example")
      };
    }
    const collapsed = snapshot("collapsed");
    toggle.focus();
    const focused = shadow.activeElement === toggle;
    toggle.click();
    const opened = snapshot("opened");
    const focusedField = shadow.activeElement === area;
    area.value = "Skipped a paragraph.";
    form.requestSubmit();
    setTimeout(function () {
      const sentText = shadow.querySelector("[data-status]").textContent;
      window.__status = 401;
      area.value = "Needs auth.";
      form.requestSubmit();
      setTimeout(function () {
        const authText = shadow.querySelector("[data-status]").textContent;
        area.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
        const result = {
          collapsed: collapsed,
          focused: focused,
          opened: opened,
          focusedField: focusedField,
          sentStatus: sentText,
          capture: window.__captures[0],
          authStatus: authText,
          escaped: panel.hidden,
          fontStillSmall: getComputedStyle(toggle).fontSize
        };
        const node = document.createElement("pre");
        node.id = "probe";
        node.textContent = JSON.stringify(result);
        document.body.appendChild(node);
      }, 30);
    }, 30);
  </script>
</body>
</html>
"""


class _Chrome:
    """Headless Chrome driven over the DevTools protocol.

    The CLI `--dump-dom` and `--screenshot` modes differ across Chrome
    builds: some never exit, and a fresh profile on CI exits with no output.
    The DevTools protocol behaves the same everywhere, so the test waits for
    the page's own probe instead of guessing from process exit codes.
    """

    def __init__(self, cwd: Path) -> None:
        if CHROME is None:
            raise RuntimeError("Chrome is not installed")
        self.profile = Path(cwd) / "chrome-profile"
        self.stderr_path = Path(cwd) / "chrome-stderr.txt"
        self.stderr = self.stderr_path.open("w", encoding="utf-8")
        # --no-zygote lets Chrome start on GitHub's Ubuntu 26.04 image, where
        # the zygote sandbox cannot create a user namespace and exits before
        # it writes DevToolsActivePort.
        self.proc = subprocess.Popen(
            [
                CHROME,
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                "--no-zygote",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-component-update",
                "--remote-debugging-port=0",
                f"--user-data-dir={self.profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=self.stderr,
        )

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=10)
        self.stderr.close()

    def _chrome_failure(self) -> str:
        self.stderr.flush()
        detail = self.stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        return f"Chrome did not open a DevTools port (exit {self.proc.poll()}).\n{detail}"

    async def _page_socket(self, session: aiohttp.ClientSession) -> str:
        port_file = self.profile / "DevToolsActivePort"
        for _ in range(100):
            if port_file.exists() and port_file.read_text().strip():
                break
            if self.proc.poll() is not None:
                break
            await asyncio.sleep(0.1)
        if not port_file.exists() or not port_file.read_text().strip():
            raise AssertionError(self._chrome_failure())
        port = port_file.read_text().split()[0]
        for _ in range(50):
            async with session.get(f"http://127.0.0.1:{port}/json/list") as response:
                targets = await response.json(content_type=None)
            pages = [item for item in targets if item.get("type") == "page"]
            if pages:
                return pages[0]["webSocketDebuggerUrl"]
            await asyncio.sleep(0.1)
        raise AssertionError("Chrome exposed no page target")

    async def _run(self, url: str, width: int, height: int, expression: str, screenshot: bool):
        async with (
            aiohttp.ClientSession() as session,
            session.ws_connect(await self._page_socket(session), max_msg_size=0) as ws,
        ):
            ids = itertools.count(1)

            async def call(method: str, params: dict | None = None) -> dict:
                message_id = next(ids)
                await ws.send_json({"id": message_id, "method": method, "params": params or {}})
                while True:
                    message = await ws.receive_json(timeout=15)
                    if message.get("id") == message_id:
                        if "error" in message:
                            raise AssertionError(f"{method}: {message['error']}")
                        return message.get("result", {})

            await call(
                "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
            )
            await call("Page.navigate", {"url": url})
            value = None
            for _ in range(100):
                result = await call(
                    "Runtime.evaluate", {"expression": expression, "returnByValue": True}
                )
                value = result.get("result", {}).get("value")
                if value:
                    break
                await asyncio.sleep(0.1)
            assert value, f"page never produced {expression!r}"
            if not screenshot:
                return value
            await asyncio.sleep(0.2)
            shot = await call("Page.captureScreenshot", {"format": "png"})
            return base64.b64decode(shot["data"])

    def probe(self, url: str) -> str:
        expression = (
            "document.getElementById('probe') && document.getElementById('probe').textContent"
        )
        value = asyncio.run(self._run(url, 1280, 800, expression, screenshot=False))
        assert isinstance(value, str)
        return value

    def screenshot(self, url: str, width: int, height: int) -> bytes:
        expression = "!!document.querySelector('[data-homelab-feedback]')"
        image = asyncio.run(self._run(url, width, height, expression, screenshot=True))
        assert isinstance(image, bytes)
        return image


def test_widget_browser_behavior_and_screenshots():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        app = create_app(
            Config(
                ha_url="https://ha.example.test",
                ha_long_lived_token="ha-token-value-long",
                ha_notify_joe_service="notify.mobile_app_pixel",
                ha_notify_jess_service="notify.mobile_app_jess",
                homelab_functions_token="broker-token",
                notification_ledger_path=str(root / "notifications.sqlite3"),
                notification_action_recorder_enabled=False,
            )
        )
        runner = web.AppRunner(app)
        loop = asyncio.new_event_loop()

        def run_loop():
            asyncio.set_event_loop(loop)
            loop.run_forever()

        threading.Thread(target=run_loop, daemon=True).start()

        async def start_broker():
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            return runner.addresses[0][1]

        broker_port = asyncio.run_coroutine_threadsafe(start_broker(), loop).result(timeout=5)

        page = PAGE.replace("__WIDGET__", f"http://127.0.0.1:{broker_port}/v1/feedback/widget.js")
        (root / "index.html").write_text(page, encoding="utf-8")
        handler = partial(SimpleHTTPRequestHandler, directory=str(root))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        page_port = httpd.server_address[1]
        page_url = f"http://127.0.0.1:{page_port}/index.html"
        chrome = None
        try:
            chrome = _Chrome(root)
            result = json.loads(chrome.probe(page_url))

            assert result["collapsed"]["collapsed"] is True
            assert result["collapsed"]["expanded"] == "false"
            assert result["collapsed"]["corner"] is True
            assert result["collapsed"]["fontSize"] != "80px"
            assert result["focused"] is True
            assert result["opened"]["collapsed"] is False
            assert result["opened"]["expanded"] == "true"
            assert result["focusedField"] is True
            assert result["collapsed"]["labelled"] is True
            assert result["collapsed"]["reader"] is True
            assert result["collapsed"]["evil"] is False
            body = json.loads(result["capture"]["body"])
            assert result["capture"]["url"] == f"http://127.0.0.1:{page_port}/v1/feedback"
            assert result["capture"]["credentials"] == "include"
            assert "Authorization" not in result["capture"]["headers"]
            assert body["kind"] == "ui"
            assert body["service"] == "reader"
            assert body["surface"] == "article"
            assert body["item_id"] == "article-9"
            assert body["app_commit"] == "abc1234"
            assert body["app_version"] == "1.4.0"
            assert body["text"] == "Skipped a paragraph."
            assert body["route"].startswith("/")
            assert body["page"].endswith("/index.html")
            assert result["sentStatus"] == "Sent."
            assert "does not carry a token" in result["authStatus"]
            assert result["escaped"] is True
            assert result["fontStillSmall"] != "80px"

            artifacts = Path(os.environ.get("FEEDBACK_WIDGET_ARTIFACTS") or root / "artifacts")
            artifacts.mkdir(parents=True, exist_ok=True)
            widget = f"http://127.0.0.1:{broker_port}/v1/feedback/widget.js"
            (root / "collapsed.html").write_text(
                f'<html data-item-id="article-9"><body style="margin:0;background:#f4f1ea;font:18px Georgia,serif"><article style="max-width:40rem;margin:3rem auto"><h1>Morning dispatch</h1><p>The button should sit in the corner and leave this article alone.</p></article><script src="{widget}" data-service="reader" data-surface="article" data-app-commit="abc1234"></script></body></html>',
                encoding="utf-8",
            )
            (root / "expanded.html").write_text(
                f'<html data-item-id="article-9"><body style="margin:0;background:#f4f1ea;font:18px Georgia,serif"><article style="max-width:40rem;margin:3rem auto"><h1>Morning dispatch</h1><p>The button should sit in the corner and leave this article alone.</p></article><script src="{widget}" data-service="reader" data-surface="article" data-app-commit="abc1234"></script><script>document.querySelector("[data-homelab-feedback]").shadowRoot.querySelector("[data-toggle]").click();</script></body></html>',
                encoding="utf-8",
            )
            for name, filename, size in (
                ("collapsed.html", "feedback-widget-collapsed.png", "1280,800"),
                ("expanded.html", "feedback-widget-expanded.png", "1280,800"),
                ("expanded.html", "feedback-widget-mobile.png", "390,844"),
            ):
                width, height = (int(part) for part in size.split(","))
                (artifacts / filename).write_bytes(
                    chrome.screenshot(f"http://127.0.0.1:{page_port}/{name}", width, height)
                )
                assert (artifacts / filename).stat().st_size > 1000
        finally:
            if chrome is not None:
                chrome.close()
            httpd.shutdown()
            asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(timeout=5)
            loop.call_soon_threadsafe(loop.stop)
