#!/usr/bin/env python3
"""
KOL Signal Bot für pump.fun (Solana-Memecoins)

Beobachtet die Wallets von KOLs (Key Opinion Leaders) live über die PumpPortal-
Daten-API, zählt für jeden KOL Gewinn/Verlust seiner abgeschlossenen Trades mit
und schickt ein Telegram-Signal, sobald ein KOL kauft, der mehr Gewinn als
Verlust macht.

Der Bot handelt NICHT selbst. Er gibt nur Signale – kaufen musst du selbst.

Start:   python kol_signal_bot.py            (Bot läuft)
Stats:   python kol_signal_bot.py stats      (Rangliste der KOLs anzeigen)
Test:    python kol_signal_bot.py testsignal (Testnachricht an Telegram)
"""

import asyncio
import json
import sqlite3
import sys
import time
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
    "debug_raw": False,            # rohe Nachrichten ausgeben (zum Prüfen der Felder)
    "db_path": "kol_trades.db",
}


# --------------------------------------------------------------------------- #
# Konfiguration
# --------------------------------------------------------------------------- #
def load_config():
    if not CONFIG_PATH.exists():
        sys.exit("config.json fehlt. Kopiere config.example.json nach config.json und trage deine Daten ein.")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = {**DEFAULTS, **json.load(f)}
    cfg["kols"] = [k for k in cfg["kols"] if k.get("wallet") and not k["wallet"].startswith("WALLET_")]
    return cfg


def log(msg):
    print(time.strftime("[%H:%M:%S] "), msg, flush=True)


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

        row = self.db.execute(
            "SELECT sol_in, sol_out, tok_in, tok_out, closed FROM positions WHERE wallet=? AND mint=?",
            (t["wallet"], t["mint"]),
        ).fetchone()

        if t["side"] == "buy":
            if row is None or row[4] == 1:
                # neue Position (oder Neueinstieg nach geschlossener -> alte überschreiben
                # wäre falsch, daher alte vorher als Historie in trades vorhanden; Statistik
                # basiert auf positions, also neue Zeile mit Suffix)
                if row is not None:
                    self._archive(t["wallet"], t["mint"])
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
                # Kauf lag vor dem Bot-Start -> Gewinn nicht berechenbar, ignorieren
                self.db.commit()
                return None
            self.db.execute(
                "UPDATE positions SET sol_out=sol_out+?, tok_out=tok_out+? WHERE wallet=? AND mint=?",
                (t["sol"], t["tokens"], t["wallet"], t["mint"]),
            )
            sol_in, sol_out, tok_in, tok_out, _ = self.db.execute(
                "SELECT sol_in, sol_out, tok_in, tok_out, closed FROM positions WHERE wallet=? AND mint=?",
                (t["wallet"], t["mint"]),
            ).fetchone()
            if tok_in > 0 and tok_out >= tok_in * closed_threshold:
                self.db.execute(
                    "UPDATE positions SET closed=1, closed_ts=? WHERE wallet=? AND mint=?",
                    (t["ts"], t["wallet"], t["mint"]),
                )
        self.db.commit()
        return self.db.execute(
            "SELECT sol_in, sol_out, tok_in, tok_out, closed FROM positions WHERE wallet=? AND mint=?",
            (t["wallet"], t["mint"]),
        ).fetchone()

    def _archive(self, wallet, mint):
        # geschlossene Position unter eindeutigem Schlüssel behalten, damit sie in der Statistik bleibt
        self.db.execute(
            "UPDATE positions SET mint = mint || '#' || CAST(closed_ts AS INTEGER) WHERE wallet=? AND mint=?",
            (wallet, mint),
        )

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
        return {
            "closed": closed,
            "wins": wins,
            "winrate": wins / closed if closed else 0.0,
            "profit": profit,
            "loss": loss,
            "pnl": profit - loss,
            "open": open_pos,
        }

    def last_signal(self, mint):
        r = self.db.execute("SELECT ts, kols FROM signals WHERE mint=?", (mint,)).fetchone()
        return r

    def save_signal(self, mint, kols):
        self.db.execute("INSERT OR REPLACE INTO signals VALUES (?,?,?)", (mint, time.time(), json.dumps(kols)))
        self.db.commit()


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def _send_telegram_sync(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
        return r.status


async def notify(cfg, text):
    print("\n" + text.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", "") + "\n", flush=True)
    if cfg["telegram_bot_token"] and cfg["telegram_chat_id"]:
        try:
            await asyncio.to_thread(_send_telegram_sync, cfg["telegram_bot_token"], cfg["telegram_chat_id"], text)
        except Exception as e:  # noqa: BLE001
            log(f"Telegram-Fehler: {e}")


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
        self.names = {k["wallet"]: k.get("name") or k["wallet"][:6] for k in cfg["kols"]}
        self.trusted = {k["wallet"] for k in cfg["kols"] if k.get("trusted")}
        self.recent_buys = defaultdict(dict)  # mint -> {wallet: (ts, sol)}

    def is_profitable(self, wallet):
        if wallet in self.trusted:
            return True, self.store.kol_stats(wallet)
        s = self.store.kol_stats(wallet)
        ok = (
            s["closed"] >= self.cfg["min_closed_trades"]
            and s["winrate"] >= self.cfg["min_winrate"]
            and (s["pnl"] > 0 if self.cfg["require_positive_pnl"] else True)
        )
        return ok, s

    def fmt_stats(self, wallet, s):
        tag = " ⭐manuell" if wallet in self.trusted else ""
        return (f"{self.names.get(wallet, wallet[:6])}{tag}: "
                f"{s['wins']}/{s['closed']} Gewinn-Trades ({s['winrate']:.0%}), "
                f"PnL {s['pnl']:+.2f} SOL")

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

        lines = []
        for w, (_, sol) in buys.items():
            _, ws = self.is_profitable(w)
            lines.append(f"• {self.fmt_stats(w, ws)} – kauft {sol:.2f} SOL")
        mint = t["mint"]
        text = (
            f"🟢 <b>KAUF-SIGNAL</b> {t['symbol']}\n"
            f"{len(buys)} profitable(r) KOL(s) kauft:\n" + "\n".join(lines) + "\n\n"
            f"Market Cap: {t['mcap_sol']:.1f} SOL\n"
            f"Mint: <code>{mint}</code>\n"
            f"https://pump.fun/coin/{mint}\n"
            f"https://dexscreener.com/solana/{mint}\n"
            f"Tx: https://solscan.io/tx/{t['sig']}\n\n"
            f"⚠️ Kein Finanzrat. Memecoins können in Sekunden auf 0 fallen."
        )
        self.store.save_signal(mint, list(buys.keys()))
        await notify(self.cfg, text)

    async def on_sell(self, t, pos):
        if not self.cfg["exit_alerts"]:
            return
        last = self.store.last_signal(t["mint"])
        if not last or t["wallet"] not in json.loads(last[1]):
            return
        sol_in, sol_out, tok_in, tok_out, closed = pos
        sold_pct = tok_out / tok_in if tok_in else 0
        result = sol_out - sol_in
        text = (
            f"🔴 <b>EXIT-HINWEIS</b> {t['symbol']}\n"
            f"{self.names[t['wallet']]} verkauft {t['sol']:.2f} SOL "
            f"(insgesamt {sold_pct:.0%} der Position{' – komplett raus' if closed else ''}).\n"
            f"Sein Ergebnis bisher: {result:+.2f} SOL\n"
            f"Mint: <code>{t['mint']}</code>"
        )
        await notify(self.cfg, text)

    async def run(self):
        if websockets is None:
            sys.exit("Bitte zuerst installieren: pip install -r requirements.txt")
        if not self.cfg["pumpportal_api_key"]:
            sys.exit("pumpportal_api_key fehlt in config.json (Wallet-Abos brauchen einen API-Key).")
        if not self.names:
            sys.exit("Keine KOL-Wallets in config.json eingetragen.")

        uri = f"wss://pumpportal.fun/api/data?api-key={self.cfg['pumpportal_api_key']}"
        backoff = 5
        log(f"Beobachte {len(self.names)} KOL-Wallets …")
        while True:
            try:
                async with websockets.connect(uri, ping_interval=20, ping_timeout=20) as ws:
                    await ws.send(json.dumps({"method": "subscribeAccountTrade", "keys": list(self.names)}))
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
                log(f"Verbindung getrennt ({e}). Neuer Versuch in {backoff}s …")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)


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
        asyncio.run(notify(cfg, "✅ <b>KOL Signal Bot</b>: Telegram-Verbindung funktioniert."))
    else:
        try:
            asyncio.run(KolBot(cfg).run())
        except KeyboardInterrupt:
            log("Beendet.")
