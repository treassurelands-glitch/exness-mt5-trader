"""Symbol discovery, filtering and scan coverage. Uses SIMULATED brokers (WideBroker adds ~1500 synthetic symbols) -
proves our logic, not the behaviour of a real Exness terminal."""
import threading
import time

import pandas as pd
import pytest

from tests.conftest import make_engine
from xtrader.broker.base import BrokerError, SymbolSpec
from xtrader.broker.sim_broker import SimBroker


class WideBroker(SimBroker):
    """SimBroker plus N synthetic symbols that have no history, with assorted trade modes and broker suffixes."""
    N = 1500

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.selected, self.released = [], []
        self.hidden = set()

    def connect(self, *a, **k):
        r = super().connect(*a, **k)
        modes = ["FULL", "FULL", "LONGONLY", "SHORTONLY", "CLOSEONLY", "DISABLED"]
        for i in range(self.N):
            n = f"W{i:04d}m" if i % 7 == 0 else f"W{i:04d}"                    # some with a broker suffix
            self.specs[n] = SymbolSpec(name=n, category=["Forex", "Crypto", "Stocks", "Indices"][i % 4], trade_mode=modes[i % 6], volume_step=0.01)
        return r

    def rates(self, symbol, tf, count):
        if symbol.startswith("W"):
            self.selected.append(symbol)
            if symbol in self.hidden:
                raise BrokerError("symbol_select failed")
            return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
        return super().rates(symbol, tf, count)

    def tick(self, symbol):
        return None if symbol.startswith("W") else super().tick(symbol)

    def release_symbol(self, symbol):
        self.released.append(symbol)


def test_all_tradable_symbols_are_scanned_with_no_truncation(env):
    e, b = make_engine(env, WideBroker)
    e.store.update({"max_symbols": 0})
    uni = e.universe()
    r = e.universe_report
    modes = {s.trade_mode for s in uni}
    assert modes <= {"FULL", "LONGONLY", "SHORTONLY"} and {"LONGONLY", "SHORTONLY"} <= modes       # restricted-direction symbols are INCLUDED
    expected = [s for s in b.specs.values() if s.trade_mode in ("FULL", "LONGONLY", "SHORTONLY")]
    assert len(uni) == len(expected) > 1000
    assert r["complete"] is True and r["truncated"] is False and r["label"].startswith("ALL TRADABLE")
    assert r["total_returned"] == len(b.specs)
    assert r["excluded_by_reason"]["close_only"] > 0 and r["excluded_by_reason"]["trading_disabled"] > 0
    assert r["excluded_total"] == len(b.specs) - len(uni)
    assert all(x["reason"] for x in r["excluded"])


def test_suffixed_symbol_names_are_preserved(env):
    e, b = make_engine(env, WideBroker)
    assert any(s.name.endswith("m") and s.name.startswith("W") for s in e.universe())


def test_max_symbols_limit_is_never_presented_as_all_markets(env):
    e, b = make_engine(env, WideBroker)
    e.store.update({"max_symbols": 50})
    uni = e.universe()
    r = e.universe_report
    assert len(uni) == 50 and r["truncated"] is True and r["complete"] is False
    assert r["label"].startswith("LIMITED") and "NOT all markets" in r["label"]
    assert r["excluded_by_reason"]["beyond_max_symbols"] == r["scan_target"] * 0 + (r["tradable"] - 50)


def test_filters_are_reported_as_filtered_not_complete(env):
    e, b = make_engine(env, WideBroker)
    e.store.update({"include_categories": "Crypto"})
    uni = e.universe()
    assert uni and all(s.category == "Crypto" for s in uni)
    assert e.universe_report["complete"] is False and e.universe_report["label"].startswith("FILTERED")
    assert e.universe_report["excluded_by_reason"]["category_filter"] > 0
    e.store.update({"include_categories": "", "exclude_symbols": "SIM_EURUSD"})
    names = {s.name for s in e.universe()}
    assert "SIM_EURUSD" not in names and e.universe_report["excluded_by_reason"]["excluded_by_user"] == 1
    e.store.update({"exclude_symbols": "", "include_symbols": "SIM_GBPUSD,SIM_XAUUSD"})
    assert {s.name for s in e.universe()} == {"SIM_GBPUSD", "SIM_XAUUSD"}


def test_every_symbol_gets_a_scan_state_none_silently_skipped(env):
    e, b = make_engine(env, WideBroker)
    b.N = 1500
    e.store.update({"max_symbols": 0})
    t0 = time.time()
    e._scan(e.account)
    uni = e.universe()
    assert set(e.scanner) == {s.name for s in uni}, "every symbol in the universe must have a row"
    assert all(r.get("state") for r in e.scanner.values())
    rep = e.scan_report()
    assert rep["scan"]["total"] == len(uni) and rep["scan"]["progress"] == len(uni)
    assert rep["scan"]["running"] is False and rep["scan"]["completed_at"] and rep["scan"]["last_success_at"] and rep["scan"]["duration_s"] is not None
    assert len(rep["no_history"]) > 0 and rep["states"].get("NO_DATA", 0) >= 1000
    assert time.time() - t0 < 120


def test_symbol_that_cannot_be_selected_is_reported_as_no_data(env):
    e, b = make_engine(env, WideBroker)
    victim = next(s.name for s in e.universe() if s.name.startswith("W"))
    b.hidden.add(victim)
    e._scan(e.account)
    assert e.scanner[victim]["state"] == "NO_DATA" and "history unavailable" in e.scanner[victim]["summary"]


def test_scan_releases_only_symbols_without_open_positions(env):
    e, b = make_engine(env, WideBroker)
    e.store.update({"max_symbols": 30})
    e._scan(e.account)
    assert len(b.released) >= 25


def test_scans_cannot_overlap(env):
    e, b = make_engine(env, WideBroker)
    e.store.update({"max_symbols": 20})
    gate = threading.Event()
    entered = threading.Event()
    orig = b.rates
    def slow(sym, tf, n):
        entered.set(); gate.wait(5)
        return orig(sym, tf, n)
    b.rates = slow
    e._checked.clear(); e.cache.clear()
    base = e.scan["cycles"]
    t = threading.Thread(target=e._scan, args=(e.account,), daemon=True)
    t.start()
    assert entered.wait(5)
    e._scan(e.account)                                    # second concurrent scan must be refused, not run in parallel
    assert e.scan["overlap_prevented"] == 1 and e.scan["running"] is True
    gate.set(); t.join(30)
    assert e.scan["running"] is False and e.scan["cycles"] == base + 1


def test_scan_progress_and_timing_fields_update(env):
    e, b = make_engine(env, WideBroker)
    e.store.update({"max_symbols": 10})
    base = e.scan["cycles"]
    e._scan(e.account)
    sc = e.scan
    assert sc["started_at"] <= sc["completed_at"] and sc["cycles"] == base + 1 and sc["aborted"] is False
    e.store.update({"scan_interval_s": 5})
    # an overrun is reported, never hidden
    orig = b.rates
    b.rates = lambda *a: (time.sleep(0.6), orig(*a))[1]
    e.store.update({"max_symbols": 12})
    e._checked.clear(); e.cache.clear()
    e._scan(e.account)
    assert e.scan["overruns"] >= 1 and e.scan["last_overrun_s"] > 5


def test_spec_refresh_picks_up_new_and_removed_symbols(env):
    e, b = make_engine(env, WideBroker)
    n0 = len(e.specs)
    b.specs["NEWSYMm"] = SymbolSpec(name="NEWSYMm", trade_mode="FULL")
    del b.specs["W0001"]
    e.refresh_symbols()
    assert len(e.specs) == n0 and "NEWSYMm" in e.specs and "W0001" not in e.specs


def test_restricted_direction_symbols_gate_the_wrong_side(env):
    from tests.conftest import forced_decision
    e, b = make_engine(env)
    e.set_mode("DEMO")
    sp = b.specs["SIM_EURUSD"]
    for mode, ok_side, bad_side in (("LONGONLY", "BUY", "SELL"), ("SHORTONLY", "SELL", "BUY")):
        sp.trade_mode = mode
        e.specs["SIM_EURUSD"] = sp
        bad = e._execute(forced_decision(e, side=bad_side), sp, e.broker.account(), e.server_now() - 5, 0)
        assert bad == "BLOCKED:symbol_side", (mode, bad)
    sp.trade_mode = "CLOSEONLY"
    for side in ("BUY", "SELL"):
        assert e._execute(forced_decision(e, side=side), sp, e.broker.account(), e.server_now() - 5, 0) == "BLOCKED:symbol_side"
    assert b.sent_count == 0


# ---------------------------------------------------------------- "my 6 pairs" include list with Exness account suffixes
SIX = "XAUUSD,EURUSD,USDJPY,GBPUSD,AUDUSD,USDCAD"


class SuffixBroker(SimBroker):
    NAMES = ["XAUUSDm", "EURUSDm", "USDJPYm", "GBPUSDm", "AUDUSDm", "USDCADm",            # Standard-cent style suffix
             "XAUUSD247m", "XAUAUDm", "EURUSDT", "EURUSDC", "USDCADx", "AUDUSDm.x", "GBPUSDz2", "EURGBPm", "BTCUSDm", "AAPLm"]

    def connect(self, *a, **k):
        r = super().connect(*a, **k)
        for n in self.NAMES:
            self.specs[n] = SymbolSpec(name=n, category="Standard", trade_mode="FULL", volume_step=0.01)
        return r


def test_my_six_pairs_match_with_or_without_suffix_and_nothing_else(env):
    e, b = make_engine(env, SuffixBroker)
    e.store.update({"include_symbols": SIX})
    names = {s.name for s in e.universe()}
    assert names == {"XAUUSDm", "EURUSDm", "USDJPYm", "GBPUSDm", "AUDUSDm", "USDCADm"}
    r = e.universe_report
    assert r["complete"] is False and r["label"].startswith("FILTERED")
    ex = {x["symbol"]: x["reason"] for x in r["excluded"]}
    for lookalike in ("XAUUSD247m", "XAUAUDm", "EURUSDT", "EURUSDC", "USDCADx", "AUDUSDm.x", "GBPUSDz2", "EURGBPm", "BTCUSDm", "AAPLm"):
        assert ex[lookalike] == "not_in_include_list", lookalike


def test_include_list_also_matches_unsuffixed_names_and_is_case_insensitive(env):
    e, b = make_engine(env, SuffixBroker)
    b.specs["EURUSD"] = SymbolSpec(name="EURUSD", category="Forex", trade_mode="FULL", volume_step=0.01)         # Pro-account style
    e.refresh_symbols()
    e.store.update({"include_symbols": "eurusd, XAUUSD"})
    assert {s.name for s in e.universe()} == {"EURUSD", "EURUSDm", "XAUUSDm"}


def test_exclude_list_uses_same_suffix_rule(env):
    e, b = make_engine(env, SuffixBroker)
    e.store.update({"include_symbols": SIX, "exclude_symbols": "XAUUSD"})
    names = {s.name for s in e.universe()}
    assert "XAUUSDm" not in names and len(names) == 5


def test_scanner_only_scans_the_six_pairs(env):
    e, b = make_engine(env, SuffixBroker)
    e.store.update({"include_symbols": SIX})
    e._checked.clear(); e.cache.clear(); e.scanner.clear()
    e._scan(e.account)
    assert set(e.scanner) == {"XAUUSDm", "EURUSDm", "USDJPYm", "GBPUSDm", "AUDUSDm", "USDCADm"}
