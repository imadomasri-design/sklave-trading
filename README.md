# KOL Signal Bot für pump.fun

Der Bot beobachtet die Wallets von KOLs live auf pump.fun, rechnet für jeden KOL aus, wie viel Gewinn und Verlust seine abgeschlossenen Trades bringen, und schickt dir ein Telegram-Signal, wenn ein **profitabler** KOL einen Coin kauft. Verkauft dieser KOL später, bekommst du einen Exit-Hinweis.

Der Bot **kauft nichts selbst** – er gibt nur Signale.

## So entscheidet der Bot, wer „profitabel“ ist

Ein KOL wird kopiert, wenn er (Werte in `config.json` änderbar):

- mindestens **3 abgeschlossene Trades** hat (`min_closed_trades`),
- mindestens **50 % Gewinn-Trades** hat (`min_winrate`),
- in Summe **mehr Gewinn als Verlust** in SOL gemacht hat (`require_positive_pnl`).

Wichtig: Der Bot kennt nur Trades, die er selbst gesehen hat. Am Anfang sind daher alle KOLs „⏳ beobachtet“ – nach ein paar Tagen Laufzeit gibt es die ersten Signale. Wenn du einen KOL schon kennst (z. B. von der Rangliste auf kolscan.io), kannst du ihn mit `"trusted": true` sofort freischalten.

## Einrichtung (ca. 10 Minuten)

1. **Python 3.10+** installieren, dann im Ordner:
   ```
   pip install -r requirements.txt
   ```
2. **PumpPortal API-Key:** auf pumpportal.fun einen Key erstellen. Wallet-Abos kosten etwas: Die verknüpfte Wallet braucht mind. 0,02 SOL, und pro 10.000 empfangene Nachrichten werden 0,01 SOL abgebucht.
3. **Telegram-Bot:** in Telegram @BotFather öffnen → `/newbot` → Token kopieren. Dann deinem Bot eine Nachricht schreiben und deine Chat-ID z. B. über @userinfobot herausfinden.
4. `config.example.json` nach `config.json` kopieren und Key, Token, Chat-ID und die **KOL-Wallet-Adressen** eintragen.
5. Testen: `python kol_signal_bot.py testsignal`
6. Starten: `python kol_signal_bot.py`

Rangliste deiner KOLs ansehen (während der Bot läuft oder danach):
```
python kol_signal_bot.py stats
```

## Wichtige Einstellungen

| Einstellung | Bedeutung |
|---|---|
| `min_buy_sol` | Kleine Test-Käufe der KOLs ignorieren |
| `confluence_count` | Auf 2 oder 3 setzen = Signal nur, wenn mehrere profitable KOLs denselben Coin kaufen (weniger, aber stärkere Signale) |
| `confluence_window_min` | Zeitfenster dafür in Minuten |
| `signal_cooldown_min` | Kein doppeltes Signal für denselben Coin |
| `exit_alerts` | Hinweis, wenn ein KOL nach dem Signal verkauft |
| `debug_raw` | `true` zeigt die rohen Daten von PumpPortal – nützlich, falls sich das Datenformat mal ändert |

## Ehrlicher Hinweis zum Risiko

- Bis eine Telegram-Nachricht ankommt und du kaufst, sind oft schon einige Sekunden vergangen. KOLs kaufen früher und günstiger als ihre Follower – manche verkaufen gezielt in die Käufe ihrer Follower hinein.
- Ein KOL, der bisher profitabel war, kann trotzdem den nächsten Trade verlieren. Die Statistik zeigt nur die Vergangenheit.
- Die meisten pump.fun-Coins verlieren fast ihren ganzen Wert. Setz nur Geld ein, dessen Verlust du verkraften kannst.
