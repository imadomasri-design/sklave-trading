#!/usr/bin/env python3
"""
KOL Signal Bot für pump.fun (Solana-Memecoins)

Beobachtet die Wallets von KOLs (Key Opinion Leaders) live über die PumpPortal-
Daten-API, zählt für jeden KOL Gewinn/Verlust seiner abgeschlossenen Trades mit
und schickt ein Telegram-Signal, sobald ein KOL kauft, der mehr Gewinn als
Verlust macht. Dazu gibt es ein Dashboard als Telegram-Mini-App.

Der Bot handelt NICHT selbst. Er gibt nur Signale – kaufen musst du selbst.

Start:   python3 kol_signal_bot.py            (Bot + Dashboard laufen)
Stats:   python3 kol_signal_bot.py stats      (Rangliste der KOLs anzeigen)
Test:    python3 kol_signal_bot.py testsignal (Testnachricht an Telegram)
"""

import asyncio
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

try:
    import websockets
except ImportError:
    websockets = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

DEFAULTS = {
    "pumpportal_api_key": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "kols": [],
    "min_closed_trades": 3,        # so viele abgeschlossene Trades, bevor ein KOL bewertet wird
    "min_winrate": 0.5,            # mind. 50 % Gewinn-Trades
    "require_positive_pnl": True,  # Summe Gewinn > Summe Verlust
    "min_buy_sol": 0.5,            # kleinere Käufe ignorieren
    "confluence_count": 1,         # so viele profitable KOLs müssen denselben Coin kaufen
    "confluence_window_min": 30,   # ... innerhalb dieser Minuten
    "signal_cooldown_min": 120,    # gleicher Coin frühestens wieder nach X Minuten
    "exit_alerts": True,           # Hinweis, wenn ein KOL nach einem Signal verkauft
    "closed_threshold": 0.9,       # Position gilt als geschlossen ab 90 % verkauft
    "dashboard": True,             # Telegram-Mini-App starten
    "dashboard_port": 8787,
    "dashboard_user_ids": [],      # Telegram-IDs, die das Dashboard sehen dürfen
    "dashboard_url": "",           # optional eigene HTTPS-Adresse statt Cloudflare-Tunnel
    "dashboard_password": "",      # Passwort für den Zugang im normalen Browser (mind. 8 Zeichen)
    "market_coins": ["bitcoin", "ethereum", "solana", "binancecoin", "ripple", "dogecoin", "cardano", "tron"],
    "debug_raw": False,            # rohe Nachrichten ausgeben (zum Prüfen der Felder)
    "db_path": "kol_trades.db",
}

UA = {"User-Agent": "Mozilla/5.0 (KOL-Signal-Bot)"}


# --------------------------------------------------------------------------- #
# Hilfsfunktionen
# --------------------------------------------------------------------------- #
def load_config():
    if not CONFIG_PATH.exists():
        sys.exit("config.json fehlt. Kopiere config.example.json nach config.json und trage deine Daten ein.")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        try:
            cfg = {**DEFAULTS, **json.load(f)}
        except json.JSONDecodeError as e:
            sys.exit(f"config.json ist fehlerhaft (Zeile {e.lineno}): {e.msg}. "
                     "Prüfe Kommas und Anführungszeichen (\" statt „ “).")
    cfg["kols"] = [k for k in cfg["kols"] if k.get("wallet") and not k["wallet"].startswith("WALLET_")]
    return cfg


def log(msg):
    print(time.strftime("[%H:%M:%S] "), msg, flush=True)


def http_json(url, timeout=10):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fmt_usd(v):
    if v is None:
        return "–"
    if v >= 1_000_000:
        return f"${v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v / 1_000:.1f}K"
    return f"${v:.0f}"


# --------------------------------------------------------------------------- #
# Datenbank: jeder Trade + daraus Positionen und KOL-Statistik
# --------------------------------------------------------------------------- #
class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(BASE_DIR / path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS trades (
                sig TEXT PRIMARY KEY, ts REAL, wallet TEXT, mint TEXT, side TEXT,
                sol REAL, tokens REAL, mcap_sol REAL, symbol TEXT
            );
            CREATE TABLE IF NOT EXISTS positions (
                wallet TEXT, mint TEXT, sol_in REAL DEFAULT 0, sol_out REAL DEFAULT 0,
                tok_in REAL DEFAULT 0, tok_out REAL DEFAULT 0, closed INTEGER DEFAULT 0,
                opened_ts REAL, closed_ts REAL, PRIMARY KEY (wallet, mint)
            );
            CREATE TABLE IF NOT EXISTS signals (
                mint TEXT PRIMARY KEY, ts REAL, kols TEXT
            );
            CREATE TABLE IF NOT EXISTS signal_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, mint TEXT,
                symbol TEXT, mcap_sol REAL, sol_usd REAL, details TEXT, msg_id INTEGER
            );
            """
        )
        self.db.commit()

    def add_trade(self, t, closed_threshold):
        """Speichert einen Trade und aktualisiert die Position. Gibt die Position zurück
        oder None, wenn der Trade schon bekannt war bzw. ignoriert wird."""
        try:
            self.db.execute(
                "INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?)",
                (t["sig"], t["ts"], t["wallet"], t["mint"], t["side"], t["sol"],
                 t["tokens"], t["mcap_sol"], t["symbol"]),
            )
        except sqlite3.IntegrityError:
            return None  # doppelte Nachricht

        q = "SELECT sol_in, sol_out, tok_in, tok_out, closed FROM positions WHERE wallet=? AND mint=?"
        row = self.db.execute(q, (t["wallet"], t["mint"])).fetchone()

        if t["side"] == "buy":
            if row is None or row[4] == 1:
                if row is not None:  # alte, geschlossene Position für die Statistik behalten
                    self.db.execute(
                        "UPDATE positions SET mint = mint || '#' || CAST(closed_ts AS INTEGER) WHERE wallet=? AND mint=?",
                        (t["wallet"], t["mint"]),
                    )
                self.db.execute(
                    "INSERT INTO positions (wallet, mint, sol_in, tok_in, opened_ts) VALUES (?,?,?,?,?)",
                    (t["wallet"], t["mint"], t["sol"], t["tokens"], t["ts"]),
                )
            else:
                self.db.execute(
                    "UPDATE positions SET sol_in=sol_in+?, tok_in=tok_in+? WHERE wallet=? AND mint=?",
                    (t["sol"], t["tokens"], t["wallet"], t["mint"]),
                )
        else:  # sell
            if row is None or row[2] == 0 or row[4] == 1:
                self.db.commit()  # Kauf lag vor dem Bot-Start -> Gewinn nicht berechenbar
                return None
            self.db.execute(
                "UPDATE positions SET sol_out=sol_out+?, tok_out=tok_out+? WHERE wallet=? AND mint=?",
                (t["sol"], t["tokens"], t["wallet"], t["mint"]),
            )
            _, _, tok_in, tok_out, _ = self.db.execute(q, (t["wallet"], t["mint"])).fetchone()
            if tok_in > 0 and tok_out >= tok_in * closed_threshold:
                self.db.execute(
                    "UPDATE positions SET closed=1, closed_ts=? WHERE wallet=? AND mint=?",
                    (t["ts"], t["wallet"], t["mint"]),
                )
        self.db.commit()
        return self.db.execute(q, (t["wallet"], t["mint"])).fetchone()

    def kol_stats(self, wallet):
        rows = self.db.execute(
            "SELECT sol_in, sol_out FROM positions WHERE wallet=? AND closed=1", (wallet,)
        ).fetchall()
        closed = len(rows)
        wins = sum(1 for a, b in rows if b > a)
        profit = sum(b - a for a, b in rows if b > a)
        loss = sum(a - b for a, b in rows if b <= a)
        open_pos = self.db.execute(
            "SELECT COUNT(*) FROM positions WHERE wallet=? AND closed=0", (wallet,)
        ).fetchone()[0]
        return {"closed": closed, "wins": wins, "winrate": wins / closed if closed else 0.0,
                "profit": profit, "loss": loss, "pnl": profit - loss, "open": open_pos}

    def last_signal(self, mint):
        return self.db.execute("SELECT ts, kols FROM signals WHERE mint=?", (mint,)).fetchone()

    def save_signal(self, mint, kols):
        self.db.execute("INSERT OR REPLACE INTO signals VALUES (?,?,?)", (mint, time.time(), json.dumps(kols)))
        self.db.commit()

    def log_signal(self, kind, mint, symbol, mcap_sol, sol_usd, details, msg_id):
        self.db.execute(
            "INSERT INTO signal_log (ts, kind, mint, symbol, mcap_sol, sol_usd, details, msg_id) VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), kind, mint, symbol, mcap_sol, sol_usd, json.dumps(details), msg_id),
        )
        self.db.commit()

    def buy_msg_id(self, mint):
        r = self.db.execute(
            "SELECT msg_id FROM signal_log WHERE mint=? AND kind='buy' ORDER BY id DESC LIMIT 1", (mint,)
        ).fetchone()
        return r[0] if r else None


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def _tg_send_sync(token, chat_id, text, buttons=None, reply_to=None):
    def post(with_markup):
        data = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if reply_to:
            data["reply_to_message_id"] = reply_to
            data["allow_sending_without_reply"] = "true"
        if buttons and with_markup:
            data["reply_markup"] = json.dumps({"inline_keyboard": buttons})
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=urllib.parse.urlencode(data).encode())
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)["result"]["message_id"]

    try:
        return post(True)
    except urllib.error.HTTPError as e:
        if e.code == 400 and buttons:  # z. B. Button-Typ nicht unterstützt -> ohne Buttons senden
            return post(False)
        raise


async def notify(cfg, text, buttons=None, reply_to=None):
    plain = text
    for tag in ("<b>", "</b>", "<code>", "</code>"):
        plain = plain.replace(tag, "")
    print("\n" + plain + "\n", flush=True)
    if cfg["telegram_bot_token"] and cfg["telegram_chat_id"]:
        try:
            return await asyncio.to_thread(_tg_send_sync, cfg["telegram_bot_token"], cfg["telegram_chat_id"],
                                           text, buttons, reply_to)
        except Exception as e:  # noqa: BLE001
            log(f"Telegram-Fehler: {e}")
    return None


def coin_buttons(mint, sig=None):
    rows = [
        [{"text": "🚀 pump.fun", "url": f"https://pump.fun/coin/{mint}"},
         {"text": "📊 Chart", "url": f"https://dexscreener.com/solana/{mint}"}],
        [{"text": "📋 CA kopieren", "copy_text": {"text": mint}}],
    ]
    if sig:
        rows[1].append({"text": "🔍 Tx", "url": f"https://solscan.io/tx/{sig}"})
    return rows


# --------------------------------------------------------------------------- #
# Marktdaten (SOL-Preis, aktuelle Market Cap)
# --------------------------------------------------------------------------- #
class Market:
    def __init__(self):
        self.sol_usd = None
        self.tokens = {}  # mint -> {mcap_usd, price_usd, symbol, name, image, ts}
        self.majors = []  # große Coins (BTC, ETH, SOL …) für die Website

    def _fetch_majors(self, ids):
        url = ("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&sparkline=true"
               "&price_change_percentage=24h&ids=" + ",".join(ids))
        out = []
        for c in http_json(url, timeout=15):
            spark = (c.get("sparkline_in_7d") or {}).get("price") or []
            step = max(1, len(spark) // 42)
            out.append({
                "id": c.get("id"), "symbol": (c.get("symbol") or "").upper(), "name": c.get("name"),
                "image": c.get("image"), "price": c.get("current_price"), "mcap": c.get("market_cap"),
                "change24h": c.get("price_change_percentage_24h"), "rank": c.get("market_cap_rank"),
                "spark": [round(v, 6) for v in spark[::step]],
            })
        order = {cid: i for i, cid in enumerate(ids)}
        return sorted(out, key=lambda c: order.get(c["id"], 99))

    async def refresh_majors(self, ids):
        try:
            self.majors = await asyncio.to_thread(self._fetch_majors, ids)
            sol = next((c for c in self.majors if c["id"] == "solana"), None)
            if sol and sol.get("price"):
                self.sol_usd = float(sol["price"])
        except Exception as e:  # noqa: BLE001
            log(f"Krypto-Kurse nicht abrufbar: {e}")

    def _fetch_sol(self):
        try:
            return float(http_json("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd")["solana"]["usd"])
        except Exception:  # noqa: BLE001
            return float(http_json("https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT")["price"])

    def _fetch_tokens(self, mints):
        out = {}
        for i in range(0, len(mints), 30):
            chunk = mints[i:i + 30]
            data = http_json("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk))
            for p in data.get("pairs") or []:
                bt = p.get("baseToken") or {}
                mint = bt.get("address")
                if mint not in chunk:
                    continue
                liq = (p.get("liquidity") or {}).get("usd") or 0
                if mint in out and out[mint]["_liq"] >= liq:
                    continue
                out[mint] = {
                    "_liq": liq,
                    "mcap_usd": p.get("marketCap") or p.get("fdv"),
                    "price_usd": float(p["priceUsd"]) if p.get("priceUsd") else None,
                    "symbol": bt.get("symbol"),
                    "name": bt.get("name"),
                    "image": (p.get("info") or {}).get("imageUrl"),
                    "change_h1": (p.get("priceChange") or {}).get("h1"),
                    "ts": time.time(),
                }
        return out

    async def refresh_sol(self):
        try:
            self.sol_usd = await asyncio.to_thread(self._fetch_sol)
        except Exception as e:  # noqa: BLE001
            log(f"SOL-Preis nicht abrufbar: {e}")

    async def refresh_tokens(self, mints):
        if not mints:
            return
        try:
            self.tokens.update(await asyncio.to_thread(self._fetch_tokens, mints))
        except Exception as e:  # noqa: BLE001
            log(f"Market-Cap-Abruf fehlgeschlagen: {e}")


# --------------------------------------------------------------------------- #
# Bot-Logik
# --------------------------------------------------------------------------- #
def _f(msg, *keys, default=0.0):
    for k in keys:
        if k in msg and msg[k] is not None:
            try:
                return float(msg[k])
            except (TypeError, ValueError):
                pass
    return default


def parse_trade(msg):
    """Wandelt eine PumpPortal-Nachricht in einen Trade um (oder None)."""
    side = str(msg.get("txType") or msg.get("side") or "").lower()
    if side not in ("buy", "sell"):
        return None
    wallet = msg.get("traderPublicKey") or msg.get("trader") or msg.get("user")
    mint = msg.get("mint")
    if not wallet or not mint:
        return None
    return {
        "sig": msg.get("signature") or f"{wallet}-{mint}-{time.time()}",
        "ts": time.time(),
        "wallet": wallet,
        "mint": mint,
        "side": side,
        "sol": _f(msg, "solAmount", "sol_amount"),
        "tokens": _f(msg, "tokenAmount", "token_amount"),
        "mcap_sol": _f(msg, "marketCapSol", "market_cap_sol"),
        "symbol": msg.get("symbol") or msg.get("name") or "",
    }


class KolBot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = Store(cfg["db_path"])
        self.market = Market()
        self.names = {k["wallet"]: k.get("name") or k["wallet"][:6] for k in cfg["kols"]}
        self.trusted = {k["wallet"] for k in cfg["kols"] if k.get("trusted")}
        self.recent_buys = defaultdict(dict)  # mint -> {wallet: (ts, sol)}
        self.connected = False
        self.started = time.time()

    # ---- Bewertung -------------------------------------------------------- #
    def is_profitable(self, wallet):
        s = self.store.kol_stats(wallet)
        if wallet in self.trusted:
            return True, s
        ok = (
            s["closed"] >= self.cfg["min_closed_trades"]
            and s["winrate"] >= self.cfg["min_winrate"]
            and (s["pnl"] > 0 if self.cfg["require_positive_pnl"] else True)
        )
        return ok, s

    def fmt_stats(self, wallet, s):
        tag = " ⭐" if wallet in self.trusted else ""
        return (f"{self.names.get(wallet, wallet[:6])}{tag}: "
                f"{s['wins']}/{s['closed']} Gewinn-Trades ({s['winrate']:.0%}), "
                f"PnL {s['pnl']:+.2f} SOL")

    def mcap_text(self, mcap_sol):
        if self.market.sol_usd and mcap_sol:
            return f"{fmt_usd(mcap_sol * self.market.sol_usd)} ({mcap_sol:.1f} SOL)"
        return f"{mcap_sol:.1f} SOL"

    # ---- Nachrichten ------------------------------------------------------ #
    async def handle(self, msg):
        if self.cfg["debug_raw"]:
            log(f"RAW {json.dumps(msg)[:400]}")
        t = parse_trade(msg)
        if not t or t["wallet"] not in self.names:
            return
        pos = self.store.add_trade(t, self.cfg["closed_threshold"])
        name = self.names[t["wallet"]]
        log(f"{name} {t['side'].upper()} {t['sol']:.2f} SOL  {t['symbol'] or t['mint'][:8]}")

        if t["side"] == "buy":
            await self.on_buy(t)
        elif pos is not None:
            await self.on_sell(t, pos)

    async def on_buy(self, t):
        ok, s = self.is_profitable(t["wallet"])
        if not ok:
            log(f"   -> kein Signal: {self.fmt_stats(t['wallet'], s)} (noch nicht qualifiziert)")
            return
        if t["sol"] < self.cfg["min_buy_sol"]:
            log(f"   -> kein Signal: Kauf unter {self.cfg['min_buy_sol']} SOL")
            return

        now = time.time()
        window = self.cfg["confluence_window_min"] * 60
        buys = self.recent_buys[t["mint"]]
        buys[t["wallet"]] = (now, t["sol"])
        for w in [w for w, (ts, _) in buys.items() if now - ts > window]:
            del buys[w]

        if len(buys) < self.cfg["confluence_count"]:
            log(f"   -> wartet auf weitere KOLs ({len(buys)}/{self.cfg['confluence_count']})")
            return

        last = self.store.last_signal(t["mint"])
        if last and now - last[0] < self.cfg["signal_cooldown_min"] * 60:
            return

        mint = t["mint"]
        details, lines = [], []
        for w, (_, sol) in buys.items():
            _, ws = self.is_profitable(w)
            details.append({"name": self.names.get(w, w[:6]), "wallet": w, "sol": sol,
                            "wins": ws["wins"], "closed": ws["closed"], "winrate": ws["winrate"],
                            "pnl": ws["pnl"], "trusted": w in self.trusted})
            lines.append(f"• {self.fmt_stats(w, ws)} – kauft {sol:.2f} SOL")

        title = t["symbol"] or mint[:6] + "…"
        text = (
            f"🟢 <b>KAUF-SIGNAL</b> {title}\n"
            f"💰 Market Cap: <b>{self.mcap_text(t['mcap_sol'])}</b>\n"
            f"📋 CA: <code>{mint}</code>\n\n"
            f"{len(buys)} profitable(r) KOL(s):\n" + "\n".join(lines) + "\n\n"
            f"⚠️ Kein Finanzrat. Memecoins können in Sekunden auf 0 fallen."
        )
        self.store.save_signal(mint, list(buys.keys()))
        msg_id = await notify(self.cfg, text, coin_buttons(mint, t["sig"]))
        self.store.log_signal("buy", mint, t["symbol"], t["mcap_sol"], self.market.sol_usd, details, msg_id)
        asyncio.ensure_future(self.market.refresh_tokens([mint]))

    async def on_sell(self, t, pos):
        if not self.cfg["exit_alerts"]:
            return
        last = self.store.last_signal(t["mint"])
        if not last or t["wallet"] not in json.loads(last[1]):
            return
        sol_in, sol_out, tok_in, tok_out, closed = pos
        sold_pct = tok_out / tok_in if tok_in else 0
        result = sol_out - sol_in
        name = self.names[t["wallet"]]
        text = (
            f"🔴 <b>EXIT-HINWEIS</b> {t['symbol'] or t['mint'][:6] + '…'}\n"
            f"{name} verkauft {t['sol']:.2f} SOL "
            f"(insgesamt {sold_pct:.0%} der Position{' – komplett raus' if closed else ''}).\n"
            f"Sein Ergebnis bisher: {result:+.2f} SOL\n"
            f"💰 Market Cap: <b>{self.mcap_text(t['mcap_sol'])}</b>\n"
            f"📋 CA: <code>{t['mint']}</code>"
        )
        msg_id = await notify(self.cfg, text, coin_buttons(t["mint"]), reply_to=self.store.buy_msg_id(t["mint"]))
        self.store.log_signal("exit", t["mint"], t["symbol"], t["mcap_sol"], self.market.sol_usd,
                              [{"name": name, "wallet": t["wallet"], "sol": t["sol"], "sold_pct": sold_pct,
                                "result": result, "closed": bool(closed)}], msg_id)

    # ---- Dashboard-Daten -------------------------------------------------- #
    def dashboard_data(self):
        db = self.store.db
        sol_usd = self.market.sol_usd
        signals = []
        for sid, ts, kind, mint, symbol, mcap_sol, s_usd, details, _ in db.execute(
                "SELECT * FROM signal_log ORDER BY id DESC LIMIT 60"):
            live = self.market.tokens.get(mint, {})
            usd_at = mcap_sol * (s_usd or sol_usd) if mcap_sol and (s_usd or sol_usd) else None
            now_usd = live.get("mcap_usd")
            signals.append({
                "id": sid, "ts": ts, "kind": kind, "mint": mint,
                "symbol": live.get("symbol") or symbol or "", "name": live.get("name") or "",
                "image": live.get("image"),
                "mcap_sol": mcap_sol, "mcap_usd": usd_at, "mcap_now_usd": now_usd,
                "change": ((now_usd / usd_at - 1) * 100) if now_usd and usd_at else None,
                "kols": json.loads(details or "[]"),
            })
        kols = []
        for w, name in self.names.items():
            ok, s = self.is_profitable(w)
            kols.append({"name": name, "wallet": w, "copied": ok, "trusted": w in self.trusted, **s})
        kols.sort(key=lambda k: k["pnl"], reverse=True)
        trades = [
            {"ts": ts, "name": self.names.get(w, w[:6]), "wallet": w, "mint": m, "side": side,
             "sol": sol, "mcap_sol": mc, "mcap_usd": mc * sol_usd if mc and sol_usd else None,
             "symbol": (self.market.tokens.get(m) or {}).get("symbol") or sym or ""}
            for ts, w, m, side, sol, mc, sym in db.execute(
                "SELECT ts, wallet, mint, side, sol, mcap_sol, symbol FROM trades ORDER BY ts DESC LIMIT 80")
        ]
        return {
            "status": {"connected": self.connected, "kols": len(self.names),
                       "copied": sum(1 for k in kols if k["copied"]), "uptime": time.time() - self.started,
                       "sol_usd": sol_usd, "now": time.time()},
            "signals": signals, "kols": kols, "trades": trades, "majors": self.market.majors,
        }

    # ---- Hintergrund-Aufgaben -------------------------------------------- #
    async def market_loop(self):
        n = 0
        while True:
            if self.cfg["market_coins"] and n % 2 == 0:
                await self.market.refresh_majors(self.cfg["market_coins"])
            if not self.market.majors:
                await self.market.refresh_sol()
            n += 1
            mints = [r[0] for r in self.store.db.execute(
                "SELECT DISTINCT mint FROM signal_log WHERE ts > ? ORDER BY id DESC LIMIT 60",
                (time.time() - 48 * 3600,))]
            await self.market.refresh_tokens(mints)
            await asyncio.sleep(30)

    async def run(self):
        if websockets is None:
            sys.exit("Bitte zuerst installieren: pip3 install -r requirements.txt")
        if not self.cfg["pumpportal_api_key"]:
            sys.exit("pumpportal_api_key fehlt in config.json (Wallet-Abos brauchen einen API-Key).")
        if not self.names:
            sys.exit("Keine KOL-Wallets in config.json eingetragen.")

        asyncio.ensure_future(self.market_loop())
        dash = None
        if self.cfg["dashboard"]:
            try:
                from dashboard import Dashboard
                dash = Dashboard(self)
                await dash.start()
            except ImportError as e:
                log(f"Dashboard nicht gestartet ({e}). Installieren: pip3 install -r requirements.txt")

        uri = f"wss://pumpportal.fun/api/data?api-key={self.cfg['pumpportal_api_key']}"
        backoff = 5
        log(f"Beobachte {len(self.names)} KOL-Wallets …")
        try:
            while True:
                try:
                    async with websockets.connect(uri, ping_interval=20, ping_timeout=20) as ws:
                        await ws.send(json.dumps({"method": "subscribeAccountTrade", "keys": list(self.names)}))
                        self.connected = True
                        log("Verbunden mit PumpPortal.")
                        backoff = 5
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(msg, dict) and "message" in msg and "txType" not in msg:
                                log(f"Server: {msg['message']}")
                                continue
                            try:
                                await self.handle(msg)
                            except Exception as e:  # noqa: BLE001
                                log(f"Fehler bei Nachricht: {e}")
                except Exception as e:  # noqa: BLE001
                    self.connected = False
                    log(f"Verbindung getrennt ({e}). Neuer Versuch in {backoff}s …")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 300)
        finally:
            if dash:
                dash.stop()


# --------------------------------------------------------------------------- #
# Kommandos
# --------------------------------------------------------------------------- #
def print_stats(cfg):
    bot = KolBot(cfg)
    rows = []
    for w, name in bot.names.items():
        ok, s = bot.is_profitable(w)
        rows.append((s["pnl"], name, s, ok))
    rows.sort(key=lambda r: r[0], reverse=True)
    print(f"{'KOL':<18}{'Trades':>7}{'Gewinne':>9}{'Quote':>7}{'Gewinn':>10}{'Verlust':>10}{'PnL':>10}{'offen':>7}  Status")
    print("-" * 96)
    for _, name, s, ok in rows:
        status = "✅ wird kopiert" if ok else "⏳ beobachtet"
        print(f"{name[:17]:<18}{s['closed']:>7}{s['wins']:>9}{s['winrate']:>7.0%}"
              f"{s['profit']:>10.2f}{s['loss']:>10.2f}{s['pnl']:>+10.2f}{s['open']:>7}  {status}")


if __name__ == "__main__":
    cfg = load_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "stats":
        print_stats(cfg)
    elif cmd == "testsignal":
        demo = "So111111111111111111111111111111111111111112"
        asyncio.run(notify(cfg, "✅ <b>KOL Signal Bot</b>: Telegram-Verbindung funktioniert.\n"
                                f"💰 Market Cap: <b>$45.2K</b>\n📋 CA: <code>{demo}</code>\n"
                                "(Beispiel – so sehen deine Signale aus)", coin_buttons(demo)))
    else:
        try:
            asyncio.run(KolBot(cfg).run())
        except KeyboardInterrupt:
            log("Beendet.")
