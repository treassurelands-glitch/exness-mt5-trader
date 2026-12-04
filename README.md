# Exness MT5 Trader

Independent Windows desktop app that scans every tradable symbol on your **locally installed Exness MetaTrader 5 terminal**, applies a transparent
confluence strategy on **closed candles**, and (only when you explicitly enable it) places and manages orders with strict risk controls.
It makes **no claim of profitability**. Not affiliated with Exness or MetaQuotes.

## Get the installer
This repository builds the installer; it was authored on Linux, so the `.exe` is produced on Windows:

* **GitHub Actions** – push the repo, run *Build Windows installer* (or push a `v*` tag). It runs the tests, freezes the app, smoke-tests it, and
  uploads `ExnessTrader-Setup-1.0.0.exe`.
* **Locally** – on Windows with Python 3.12 and Inno Setup 6: `powershell -ExecutionPolicy Bypass -File build.ps1`.

The installer bundles Python, all libraries, the MetaTrader5 bridge package, the dashboard UI, and (if downloadable at build time) the Edge WebView2
runtime. End users install nothing else except the Exness MT5 terminal itself (which this project cannot redistribute). Unsigned installers trigger
a SmartScreen warning; sign with your own code-signing certificate for distribution.

## First-run checklist (do this on a DEMO account)
1. Install the Exness MT5 terminal, log in to a **demo** account, and enable **Algo Trading** (toolbar button) and *Tools → Options → Expert Advisors → Allow algorithmic trading*.
2. Start **Exness MT5 Trader** → *Attach to running MT5 terminal*. Check *Diagnostics* (terminal connected, symbols loaded, price clock skew small).
3. Leave it in **Analysis only** for a few sessions; read the *Decision audit* to see why setups were accepted or rejected.
4. *Enable DEMO execution*. Verify on the terminal that orders carry SL/TP and sizes match the risk setting.
5. Only after extended demo testing consider REAL: connect a real account in the terminal, then *Enable REAL execution…* (typed phrase + re-typed account number + acknowledgement).
6. To try the UI with no terminal: Start-menu shortcut **Exness MT5 Trader (offline simulator)** – synthetic prices, never allowed to arm REAL.

## Strategy (all values configurable in *Strategy*)
| Component | Rule |
|---|---|
| Trigger | Bullish/bearish **engulfing** candle whose **volume exceeds each of the prior 5 completed candles** (strictly greater; MT5 tick volume) |
| EMA trend | EMA fast > slow and close > slow (mirrored for sells); optional long EMA filter |
| Multi-timeframe | Same EMA test on a higher timeframe (default H4), using only *completed* higher-timeframe candles |
| SMA | Close beyond SMA and SMA sloping the same way over N bars |
| Hourly pivots | Classic P/R1/R2/S1/S2 from the last completed H1 candle; need bias + room (in R) to the next level |
| Momentum | Sum of bullish bodies vs bearish bodies over N candles must favour the trade by the configured ratio |
| Daily range box / ADR | Today's high–low vs average daily range of completed days; reject exhausted ranges and entries at the wrong end of the box; ADR also caps stop size |
| Confluence | Trigger + every *required* check + at least *N* of the remaining enabled checks |
| Entry | Next price after the candle close (market), never mid-candle |
| Stop / target | Stop beyond pattern extreme + ATR buffer (rejected if too wide); take-profit = R multiple |
| Exit | Server-side SL/TP, break-even, ATR trailing (only ever tightens), optional close through slow EMA, optional time stop |
| Invalidation | Price crosses stop before entry, drifts > X R from signal close, or signal older than N candles |

## Safeguards (final authority – nothing above them can bypass these)
Mode starts OFF on every launch and is never persisted · REAL needs real-account detection + typed phrase + re-typed login + acknowledgement ·
any account/type change drops to OFF · server-side SL/TP on every order · risk-based sizing rounded **down** to broker step (never rounded up to the
minimum lot) · broker volume/stop-level/freeze-level validation · `order_check` before send · margin & margin-level checks · stale-price, spread
(% of stop and absolute), slippage (deviation) and entry-drift controls · max positions, per-symbol, per-currency and total open-risk limits ·
daily-loss lock (latched for the day) · drawdown lock (manual reset) · persisted duplicate-signal keys + in-flight lock + one position per symbol ·
unknown order results are **reconciled against the terminal, never blindly retried** (otherwise trading halts) · connection-loss halt with
automatic reconnect · emergency stop (closes this app's positions, latched across restarts, deliberate reset).
Optional external AI can only **veto**; it runs before, and never replaces, the risk layer; its key is DPAPI-encrypted and never displayed.

## Local bridge security
The UI talks to a Flask server bound to `127.0.0.1` on a random port, requiring a per-launch random token, with Host/Origin validation (anti
DNS-rebinding / cross-site) and no CORS. The MT5 link itself is the official `MetaTrader5` package's local IPC to your running terminal. Account
passwords entered for optional login are used once and never stored. Only one app instance can run (prevents duplicate trading).

## Phone companion
Settings -> **Phone access** -> Enable, then **New pairing code**. On a phone on the same Wi-Fi open the address shown (e.g. `http://192.168.1.23:8765`), enter the 6-digit code, then use the browser's "Add to Home screen". The phone shows status, chart, positions, signals and log, and has **Emergency Stop**, an **Analysis only / DEMO** switch and a **Close position** button for the bot's own positions. It cannot enable REAL, change settings or reset an emergency stop. Off every time the app starts; plain HTTP, so trusted Wi-Fi only; Windows may ask to allow the app on Private networks.

## What has and has not been verified
See `docs/VERIFICATION_REPORT.md` for the item-by-item result (PASS / FAIL / NOT TESTED) with evidence and limitations.
* **Verified (automated, 204 tests incl. slow replay):** indicators, strategy, backtester, every risk gate, exact Decimal volume-step rounding (steps
  0.01/0.1/0.25/0.5/1.0, never rounded up), emergency-stop vs order-submission mutual exclusion with a final re-check before `order_send`,
  DONE/PLACED/PARTIAL/rejected handling and reconciliation without blind retries, full-universe scanning (~1500-symbol test), mode confirmation rules,
  and the MT5 bridge against a **fake** `MetaTrader5` module. These use the offline simulator / fakes and are **not** tests of a real Exness terminal.
* **NOT verified here:** a real Exness DEMO connection, real BUY/SELL execution, real filling-policy behaviour, the Windows build/installer. Run
  `python tools/demo_verify.py discover` (read-only) and then `trade` on a DEMO terminal; it never touches REAL and never forces a signal.
* Backtests use your data (terminal history or pasted CSV); costs beyond the entered spread (swap, commission) are not modelled.

## Development
```
pip install -r requirements.txt pytest
python -m pytest -q            # add -m "not slow" to skip the ~25s replay test
python app.py --simulator      # offline simulator (opens a window, or use --no-window and open the printed URL)
```
Layout: `xtrader/indicators.py` + `strategy.py` (rules) · `backtest.py` · `risk.py` (pure gates) · `engine.py` (scan/execute/manage) ·
`broker/` (MT5 bridge, simulator) · `server.py` + `ui/index.html` (dashboard, incl. read-only Chart page) · `installer/`, `xtrader.spec`, `build.ps1` (packaging).
