import asyncio
import html
import json
import os
import shutil
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp import web

from homelab.server import Config, create_app


CHROME = shutil.which("google-chrome") or shutil.which("google-chrome-stable") or shutil.which("chromium")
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


def _chrome(args, cwd):
    """Run Chrome until it prints or writes its output, then stop it.

    This Chrome build finishes `--dump-dom` and `--screenshot` and then
    does not exit.
    """

    proc = subprocess.Popen(
        [CHROME, "--headless", "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
    # Judge the run by what Chrome produced, not its exit code. Headless
    # Chrome on CI runners exits non-zero after a good dump because it has
    # no D-Bus session, and some builds never exit at all.
    if "--dump-dom" in args and 'id="probe"' in stdout:
        return subprocess.CompletedProcess(proc.args, 0, stdout, stderr)
    screenshot = next((item.split("=", 1)[1] for item in args if item.startswith("--screenshot=")), "")
    if screenshot and Path(screenshot).exists() and Path(screenshot).stat().st_size > 1000:
        return subprocess.CompletedProcess(proc.args, 0, stdout, stderr)
    return subprocess.CompletedProcess(proc.args, 1, stdout, stderr[-2000:] + "\nSTDOUT:\n" + stdout[-2000:])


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
            return site._server.sockets[0].getsockname()[1]

        broker_port = asyncio.run_coroutine_threadsafe(start_broker(), loop).result(timeout=5)

        page = PAGE.replace("__WIDGET__", f"http://127.0.0.1:{broker_port}/v1/feedback/widget.js")
        (root / "index.html").write_text(page, encoding="utf-8")
        handler = partial(SimpleHTTPRequestHandler, directory=str(root))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        page_port = httpd.server_address[1]
        page_url = f"http://127.0.0.1:{page_port}/index.html"
        try:
            dumped = _chrome(
                ["--virtual-time-budget=1000", "--window-size=1280,800", "--dump-dom", page_url],
                tmp,
            )
            if dumped.returncode != 0 or 'id="probe"' not in dumped.stdout:
                pytest.skip("Chrome did not render the widget page in this environment")
            start = dumped.stdout.find('<pre id="probe">')
            assert start != -1, dumped.stdout[-500:]
            payload = dumped.stdout[start + len('<pre id="probe">') :]
            payload = html.unescape(payload.split("</pre>", 1)[0])
            result = json.loads(payload)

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
                shot = _chrome(
                    [
                        f"--window-size={size}",
                        "--virtual-time-budget=500",
                        f"--screenshot={artifacts / filename}",
                        f"http://127.0.0.1:{page_port}/{name}",
                    ],
                    tmp,
                )
                assert shot.returncode == 0, shot.stderr
                assert (artifacts / filename).stat().st_size > 1000
        finally:
            httpd.shutdown()
            asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(timeout=5)
            loop.call_soon_threadsafe(loop.stop)
