# Verification report - fix-and-verify assignment

Date: 2026-12-03. Environment: Linux cloud sandbox (no Windows, no MetaTrader 5 terminal, no Exness account, no working GitHub token).
**Every "tested" statement below is against the offline simulator or a fake `MetaTrader5` module unless it says otherwise. None of it is a real MT5 test.**
No REAL trading was performed or enabled. Strategy rules, indicator maths, risk defaults (1%), pages, backtester and installer architecture were not changed.

Full suite: `python -m pytest tests` -> **204 passed** (including the slow replay test). No test was deleted or weakened.

| # | Item | Result | Evidence / limitation |
|---|------|--------|------------------------|
| A | Source fixes | PASS (code + simulator tests) | See "Fixes" below. |
| B | Strategy/architecture preserved | PASS | indicators.py, strategy.py, backtest.py, analytics.py, ai.py unchanged; all pre-existing tests kept and passing. |
| C | Tests passed | PASS | 170/170, incl. slow. |
| D | Windows exe built | PASS | GitHub Actions run #1 (workflow_dispatch, commit a1dd959) succeeded in 3m52s on windows-latest and ran the non-slow tests before building. |
| E | Installer generated/downloadable | PASS (artifact listing) | Artifact `ExnessTrader-Setup` (~47 MB, not expired) was produced; user reports downloading it. |
| F | Installed app starts | PASS (user-reported) | User installed it and connected it to their MT5 terminal. Not independently verified by me. |
| G | Real Exness DEMO connection | NOT TESTED | Run `tools/demo_verify.py discover` on the DEMO PC. |
| H | Complete symbol discovery | PASS on simulator (1,500+ symbols, no truncation, exclusions with reasons); real terminal NOT TESTED | tests/test_universe.py. |
| I | Real DEMO BUY | NOT TESTED (pending) | Simulated BUY passes in tests/test_execution.py - not an MT5 test. |
| J | Real DEMO SELL | NOT TESTED (pending) | Same. |
| K | SL/TP/BE/trailing | PASS on simulator (management recorded successful only when the broker confirms); real terminal NOT TESTED | test_execution.py. |
| L | Emergency-stop concurrency & flattening | PASS on simulator with pause hooks and a stress test; real terminal NOT TESTED | tests/test_concurrency.py (17 tests). |
| M | DEMO/REAL switching & safeguards | PASS on mock accounts (REAL needs phrase + re-typed login + acknowledgement; SIM never REAL; account change drops to OFF) ; real DEMO NOT TESTED | test_engine.py, test_execution.py. |

## Fixes (Phase 1/2/6)
1. Emergency latch set first without locks and persisted; `exec_lock` makes final re-check + signal claim + send one step; bounded wait; late fills are flattened; own pending orders cancelled; failures reported, `confirmed_flat` only if verified.
2. DONE / PLACED / PARTIAL / rejected distinguished; PLACED or unknown is reconciled against terminal positions, never retried, never recorded as a fill; trades and risk recorded on the actual volume and price.
3. Exact Decimal sizing, volume rounded down to true step multiples, never raised to minimum, max_lot/volume_max respected.
4. Filling policy read from symbol flags/exec mode, `order_check` preflight, same logic for closes (code path tested only against a fake MT5).
5. Scanner: all tradable symbols (FULL/LONGONLY/SHORTONLY), exclusions with reasons, `max_symbols` shown as LIMITED, non-overlapping cycles, diagnostics endpoints and UI.
6. Pre-existing bugs fixed: retcode 10032 treated as unknown; SELL passing the gate on CLOSEONLY/DISABLED symbols.

## Changes that need your approval (behaviour/safety, flagged per the assignment)
* `protection_failed` halt: if SL/TP cannot be confirmed on a new position, it is closed and new entries halt until cleared.
* `spec_fresh` gate: the symbol specification is re-read from the terminal immediately before sizing; failure blocks the order.
* Position management (BE/trailing) also runs between symbols during a long scan.
* Filling preference order: entries FOK then IOC; closes IOC then FOK (RETURN only for non-market execution).
Tell me to revert any of these.

## What you must do for D-G, I, J
1. Provide a GitHub repo (and a valid token) so the Windows workflow can build `ExnessTrader-Setup-1.0.0.exe`, or push the project yourself and run the workflow.
2. On the Windows PC with the Exness **DEMO** terminal logged in: `python tools/demo_verify.py discover`, then `python tools/demo_verify.py trade --minutes 240`. BUY/SELL stay PENDING until the unchanged strategy produces genuine setups. Send back `demo_verify_evidence.json`.

## Post-install findings
* User reported text in the app window could not be selected/copied (pywebview default `text_select=False`, not deliberate) - fixed with approval: text selection enabled, 'Copy details' on audit records and 'Copy diagnostic report' on Diagnostics (no secrets). UI only; no strategy/risk change. Checked in a headless browser against the simulator.
* User reported no trades on their real DEMO terminal. Their exported pages showed 'Range used: -' on all 223 symbols and every trigger that passed engulfing+volume rejected as 'Insufficient history for ATR/ADR'. **Root cause (pre-existing bug, found from the user's real-terminal data):** the live scan dropped today's still-forming D1 candle, so today's ADR was empty all day; the backtester kept it, so backtests were unaffected. Reproduced on the simulator; fixed with the user's approval (forming D1 row kept only as a date key; ADR/previous-day levels are shifted one day, so no look-ahead). Regression tests: `test_live_scan_has_adr_for_the_current_day` (fails without the fix, verified) and `test_todays_forming_daily_bar_does_not_leak_into_todays_adr`.
* The earlier copy fix made `.pill` text non-selectable, so State/Result/Excluded text copied as blank - corrected.
* Added (approved) a read-only **Chart** page: closed candles, EMAs/SMA, hourly pivots, setup markers, bid/ask; `/api/chart` is token-protected and never places orders.
* Chart now flows like MT5 (display only): the candle still forming is drawn live and bid/ask/price tag update about once a second via `/api/chart/live`; a full reload happens when a candle closes (or every 30 s). Signals and indicators still use closed candles only. Checked against the simulator in a headless browser (6 live polls in ~7 s, bid changing); real-terminal latency NOT TESTED.
* Added (user request) a **'Use my 6 pairs only'** Settings button: include list XAUUSD, EURUSD, USDJPY, GBPUSD, AUDUSD, USDCAD, matched with or without one exact lowercase Exness suffix (m/c/z/r) - never a prefix match (EURUSD does not match EURUSDT or XAUUSD247m). Scanning/trading scope only; no strategy rule or risk limit changed. Simulator tests only; the real symbol names on the user's account (e.g. XAUUSDm) NOT TESTED beyond that rule.
* Added (user request, approved options: companion over the same Wi-Fi; view + Emergency Stop + switch ANALYSIS/DEMO): **Phone access**. The trading engine and MT5 connection stay on the PC; the phone opens `http://<PC LAN address>:8765` (installable to the home screen) after pairing with a one-time 6-digit code. Security: OFF at every app start; binds only to the PC's private LAN address; refuses non-private client addresses (explicit RFC1918/loopback/link-local/ULA allow-list - Python's `is_private` was found too broad by the tests and is NOT used), private-IP/.local Host header on our port only, Origin check, no CORS, pairing code single-use/5 min/locks after 5 wrong tries, per-address lock-out, token stored only as a SHA-256 hash, revocable, every phone action logged with device name. Allow-listed endpoints only: settings, connect, API keys, close/cancel, emergency RESET, diagnostics are unreachable; **REAL can never be enabled from the phone (403)**. 23 tests (`tests/test_phone.py`) plus a phone-viewport browser check against the simulator. LIMITS: plain HTTP (no TLS) so only for a trusted Wi-Fi; works on the same network only (not from mobile data); no QR code (no library available - type the address and code); Windows Firewall will ask to allow Private networks; not tested on a real phone/LAN. No native Android/iOS app was built (iPhone impossible from here).
* Phone page also got a **Close position** button (approved): closes only the bot's own positions (manual ones are refused with 403 and left to the MT5 app); the outcome shown is the terminal's confirmed result; logged with the device name. A JavaScript syntax check of both pages (`node --check`) was added to the test suite after a stray brace in the first version of this button was caught by a browser run, not by the Python tests.
* Still NOT TESTED on the real terminal: that live setups now pass the gates and that a real DEMO order fills. No simulated result is claimed as an MT5 test.

## Dashboard redesign (mock-up style)
- Single-screen dashboard: account cards, live chart (EMA fast/slow/long, SMA, hourly pivots, markers, forming candle, bid/ask, 1 s refresh), controls, open positions, activity log (`/api/events`), footer status bar.
- Verified only against the SIMULATOR in a headless browser (layout, no console errors, no overflow at 1400 px and 390 px). Not verified on a real MT5 terminal.
- Deliberately NOT copied from the mock-up: Exness branding and the "Profitable" tagline (no profit claims); fixed 25-pip SL/TP (strategy change, needs approval); news filter (no data source); "Clear Log" (audit trail is not erasable, "Copy log" instead); Live Trading still requires the typed confirmation.

## Optional fixed-pip stop-loss / take-profit mode (user-approved)
- Setting `exit_mode` = `structure` (default, unchanged) or `fixed_pips` with `sl_pips` / `tp_pips`, chosen by the user; never changes on its own.
- Safety unchanged: risk-based position sizing, broker stop validation, spread/drift/invalidation gates and the stop-distance ATR/ADR limits all still apply. A fixed stop outside those limits is REJECTED and explained, never silently clamped.
- Verified with unit tests, a backtest run and a simulator browser check only; not tested on a real MT5 terminal.

## "Maximum" entry level (user-chosen)
- One-tap dashboard button: trend filters (EMA, higher-timeframe) become optional and min confluence is 0. Engulfing + higher volume + valid stop distance still required. Standard restores the defaults.
- Not weakened: risk-based sizing, stop-distance limits, broker stop validation, spread/drift/age gates, daily-loss/drawdown limits, Emergency Stop, REAL typed confirmation.
- More entries means more losing trades as well; no profitability claim. Order fills still untested on a real terminal.

## Dashboard rebuilt to the user's mock-up layout
- Header (logo, title, tagline, connection pill, Emergency Stop), icon sidebar, Account / Trading Controls (Auto Trade ON/OFF, Emergency Stop, risk, timeframe) / Market Scanner row, live chart with OHLC header, Quick Settings, Open Trades, Activity Log, bottom status bar. Dark theme.
- Auto Trade ON = DEMO (or REAL with the typed confirmation on a real account); OFF = Analysis only. Volume filter shown as always on; news filter shown as unavailable; "Copy log" instead of "Clear Log".
- Checked in a headless browser against the SIMULATOR only.

## Manual BUY / SELL buttons (user-requested)
- Dashboard chart header: BUY / SELL for the selected symbol, with a confirmation dialog. Goes through the same sizing, spread, margin, exposure, broker and emergency/halt gates as automatic trades; stop = 2 x ATR (or the user's fixed pips), TP per the user's mode. Audited as MANUAL.
- DEMO/SIM accounts: allowed with Auto Trade OFF (never arms automatic trading). REAL accounts: only after REAL execution has been enabled with the typed confirmation.
- Verified against the SIMULATOR only (simulator spreads exceed the default spread gate, so tests widen that allowance); not tested on a real terminal.

## Controlled hedging (user-requested, OFF by default)
- Settings → Hedging (and a checkbox in Quick Settings). Rules: only this bot's own trades; trigger = floating loss of N pips or x ATR; ONE opposite hedge per trade, remembered in the database (never re-opened, never an infinite loop); hedge size = initial x ratio (ratio capped at 1.0, no multipliers); no hedge above the spread limit or on a NETTING/EXCHANGE account; basket exit on combined net profit incl. swap and commission; trailing stop on the hedge; emergency equity stop (% of balance) that triggers the normal Emergency Stop.
- Hedge protective levels mirror the trade: stop = the trade's take-profit, target = the trade's stop-loss. An orphan hedge (its trade is gone) is closed.
- Honest limits: a 1:1 hedge freezes the loss rather than removing it, so the basket target is normally reached only after the hedge's trailing stop has banked profit or with a partial (<1.0) hedge. Commission at exit is not yet known when the basket is evaluated. Basket target is in account currency (no pip-based target).
- Verified with simulator unit tests (14) only; not tested on a real hedging account.

## Multiple simultaneous trades
- New settings (Settings → Risk, all persisted; old settings files upgrade with safe defaults): Max trades per symbol 1-50, Allow multiple entries (default OFF), Minimum seconds between AUTO entries on a symbol (default 45, applies when multiple entries are ON), Max AUTO / MANUAL / HEDGE trades. Max open trades (total) stays 1-100.
- Orders are stamped by category: AUTO (XT), MANUAL (XM), HEDGE (XH). Positions of other magic numbers count only toward the total. Hedges count toward total/margin/exposure but not toward the AUTO or per-symbol entry limits.
- Every extra trade is sized on its own from current equity and passes margin, spread, currency-exposure, aggregate-risk (max total open risk), daily-loss halt and duplicate-signal checks. Daily loss is enforced as a lock once reached (realised + floating); it is not pre-projected across trades that are still open.
- Hedging: one hedge per original, tracked independently; never a hedge of a hedge; restart-safe (hedged parents and signal keys are stored in the database). A hedge cycle bug found by these tests (stale position count allowing 2 hedges past a limit of 1) was fixed.
- No 45-second restriction existed in this code base; the interval is a new, configurable setting.
- Tested with the simulator/mocked broker only (258 tests). No Exness DEMO integration test was run from here; run tools/demo_verify.py on the PC against a DEMO account. REAL was never enabled.

## Equity goal / equity protection kill-switch
- Settings → Risk: Enable Equity Goal (fixed amount or %), Enable Equity Protection (% or fixed). Starting equity is captured from the live MT5 account when a protection is enabled; target/stop are calculated from it and recalculated if the value changes. Status card + prominent banner on every page.
- Checks ACTUAL equity (not balance) every engine cycle, inside the bot service, so it runs with the window closed. Re-checked again right before any order is sent.
- On trigger: state saved first (survives restart), trading latched (autonomous, manual, hedge), mode OFF, then EVERY position and pending order on the connected account (MANUAL, AUTO, HEDGE and positions placed by hand in the terminal) is closed and re-read from MT5. "Closed" is only reported after MT5 confirms; otherwise the lock stays and closing is retried each cycle (also after a reconnect or restart).
- Reset: typed ACKNOWLEDGE, only after MT5 confirms the account is flat, then the user chooses a new baseline from current equity or switches that protection off. Trading stays OFF; the old Emergency reset cannot bypass it. A different account never reuses an old baseline.
- Tested with mocked MT5 (simulator) only: fixed and % targets, balance vs equity, multiple trades, hedges, loss protection, disconnect during closing, close failures with retry, restart after activation and mid-closing, reset, duplicate-execution prevention, orders blocked while locked (280 tests). No Exness DEMO integration run from here; REAL never enabled.

## Lag, order acceptance and fit-to-window (latest)
- All native `confirm()`/`prompt()` pop-ups replaced with in-app dialogs (suspected cause of buttons doing nothing inside the desktop window). Checked in a browser against the SIMULATOR only: Auto Trade ON opens the in-app dialog. NOT verified inside the real WebView2 window or on a real MT5/Exness DEMO.
- Dashboard fits a 1200x800 window (also 1000x650) with no page scroll; falls back to scrolling on very small windows. Window default is now 1200x800.
- Speed: unchanged panels are not re-rendered, polling pauses while the window is hidden and never overlaps, server caches state (0.4 s) and live chart (0.5 s); the cache is cleared on every write. Not profiled on a real terminal.
- Full suite: 280 passed.

## Compact window
- Default window 720x480 (min 600x400); the 1200x800 layout is scaled down (50-100%) to fit, so the dashboard looks the same, only smaller. Checked in a browser against the simulator at 720x480 and 960x600 (no scroll, no console errors). Not checked in the real WebView2 window.

## Halt dialog, manual buttons, arm-now (latest)
- Found from a user screenshot: a drawdown halt (20% vs 10% limit) plus a latched emergency stop blocked every order by design, with no clear explanation. Auto Trade ON and BUY/SELL now open a "Trading is halted" dialog with a review-and-clear flow (drawdown clear, typed RESET for emergency); trading stays OFF afterwards.
- Bug fixed: `manualTrade` had been lost in the layout rewrite (BUY/SELL did nothing); restored. Also fixed: the chart symbol stayed empty when the page loaded before the first scan (chart blank, "Pick a symbol first"); now retried. Also fixed: chained in-app dialogs were cancelled by a stale close event.
- Auto Trade ON now acts within one scan cycle (~5 s) on a signal already accepted for the latest closed candle (one pass only), through `_execute`, so every gate (signal age, duplicate, spread, risk, halts) still applies. tests/test_arm_now.py (simulator only). The signal-age setting (default 0.5 candle) still blocks older signals.
- Browser-checked against the simulator only; not verified on a real MT5/Exness DEMO.
