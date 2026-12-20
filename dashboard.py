"""
Telegram-Mini-App (Dashboard) für den KOL Signal Bot.

- Kleiner Webserver (aiohttp), der die Mini-App (webapp/index.html) und die Daten als JSON liefert.
- Öffentliche HTTPS-Adresse über einen kostenlosen Cloudflare-Tunnel (cloudflared).
- Setzt in Telegram den Menü-Button „📊 Dashboard“ auf diese Adresse.
- Nur Telegram-Nutzer aus "dashboard_user_ids" dürfen die Daten sehen (Prüfung der Telegram-Signatur).
"""

import asyncio
import hashlib
import hmac
import json
import re
import shutil
import time
import urllib.parse
import urllib.request
from pathlib import Path

from aiohttp import web

BASE_DIR = Path(__file__).resolve().parent
WEBAPP_HTML = BASE_DIR / "webapp" / "index.html"
TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def log(msg):
    print(time.strftime("[%H:%M:%S] "), msg, flush=True)


# --------------------------------------------------------------------------- #
# Telegram-Signatur prüfen (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)
# --------------------------------------------------------------------------- #
def check_init_data(init_data, bot_token, max_age=24 * 3600):
    """Gibt die Telegram-User-ID zurück, wenn initData echt ist, sonst None."""
    if not init_data or not bot_token:
        return None
    pairs = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        return int(json.loads(pairs.get("user", "{}")).get("id"))
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------- #
# Webserver
# --------------------------------------------------------------------------- #
class Dashboard:
    def __init__(self, bot):
        self.bot = bot
        self.cfg = bot.cfg
        self.allowed = {int(x) for x in self.cfg.get("dashboard_user_ids", []) if str(x).lstrip("-").isdigit()}
        self.started = time.time()
        self.connected = False
        self.public_url = None

    def _auth(self, request):
        pw = str(self.cfg.get("dashboard_password") or "")
        given = request.headers.get("X-Access-Key", "")
        if len(pw) >= 8 and given and hmac.compare_digest(given.encode(), pw.encode()):
            return "browser"
        uid = check_init_data(request.headers.get("X-Init-Data", ""), self.cfg["telegram_bot_token"])
        if uid is None:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "Bitte über Telegram öffnen oder mit Passwort anmelden."}),
                                       content_type="application/json")
        if uid not in self.allowed:
            raise web.HTTPForbidden(text=json.dumps({
                "error": f"Kein Zugriff. Trag deine Telegram-ID {uid} in config.json bei \"dashboard_user_ids\" ein und starte den Bot neu.",
                "user_id": uid}), content_type="application/json")
        return uid

    async def index(self, request):
        return web.FileResponse(WEBAPP_HTML, headers={"Cache-Control": "no-store"})

    async def api_data(self, request):
        self._auth(request)
        return web.json_response(self.bot.dashboard_data(), headers={"Cache-Control": "no-store"})

    async def start(self):
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/api/data", self.api_data)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        port = int(self.cfg.get("dashboard_port", 8787))
        await web.TCPSite(runner, "127.0.0.1", port).start()
        log(f"Dashboard läuft lokal auf http://127.0.0.1:{port}")
        if not self.allowed:
            log("Hinweis: \"dashboard_user_ids\" ist leer – das Dashboard zeigt dir beim Öffnen deine ID an.")

        url = self.cfg.get("dashboard_url") or await self._start_tunnel(port)
        if url:
            self.public_url = url
            await self._set_menu_button(url)

    async def _start_tunnel(self, port):
        exe = shutil.which("cloudflared") or next(
            (p for p in ("/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared", str(BASE_DIR / "cloudflared"))
             if Path(p).exists()), None)
        if not exe:
            log("cloudflared nicht gefunden – Dashboard nur lokal. Installieren: brew install cloudflared")
            return None
        proc = await asyncio.create_subprocess_exec(
            exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self._tunnel_proc = proc
        async def find_url():
            while True:
                line = (await proc.stdout.readline()).decode(errors="ignore")
                if not line:
                    return None
                m = TUNNEL_RE.search(line)
                if m:
                    return m.group(0)

        try:
            url = await asyncio.wait_for(find_url(), timeout=45)
        except asyncio.TimeoutError:
            url = None
        if url:
            log(f"Dashboard online: {url}")
            asyncio.ensure_future(self._drain(proc))
            await asyncio.sleep(3)  # Tunnel braucht kurz, bis er erreichbar ist
            return url
        log("Cloudflare-Tunnel konnte nicht gestartet werden – Dashboard nur lokal.")
        return None

    async def _drain(self, proc):
        while await proc.stdout.readline():
            pass

    async def _set_menu_button(self, url):
        token = self.cfg["telegram_bot_token"]
        if not token:
            return
        body = {"menu_button": json.dumps({"type": "web_app", "text": "📊 Dashboard", "web_app": {"url": url}})}

        def call(method, data):
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                         data=urllib.parse.urlencode(data).encode())
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)

        try:
            await asyncio.to_thread(call, "setChatMenuButton", body)
            log("Telegram: Button „📊 Dashboard“ im privaten Chat mit dem Bot gesetzt.")
            for uid in self.allowed:
                try:
                    await asyncio.to_thread(call, "setChatMenuButton", {**body, "chat_id": uid})
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log(f"Telegram-Menü-Button konnte nicht gesetzt werden: {e}")

    def stop(self):
        proc = getattr(self, "_tunnel_proc", None)
        if proc and proc.returncode is None:
            proc.terminate()
