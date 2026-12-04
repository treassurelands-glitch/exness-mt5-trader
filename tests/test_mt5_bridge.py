"""MT5Broker against a FAKE, STATEFUL MetaTrader5 module.

This verifies OUR logic (request construction, filling-policy selection, DONE/PLACED/PARTIAL handling, reconciliation,
confirmation of closes/modifications). It is NOT evidence that a real Exness terminal behaves this way - see the
verification report: real-terminal behaviour is NOT TESTED in this repository's automated suite.
"""
import types

import numpy as np
import pytest

from xtrader.broker.base import BrokerError, OrderRequest, ResultUnknown
from xtrader.broker.mt5_broker import MT5Broker


class NS(types.SimpleNamespace):
    pass


def spec(name, path, flags, exemode=2, trade_mode=4, digits=5, point=1e-5, vmin=0.01, step=0.01, stops=0):
    return NS(name=name, path=path, digits=digits, point=point, trade_tick_size=point, trade_tick_value=1, trade_tick_value_loss=1,
              trade_contract_size=100000, volume_min=vmin, volume_max=200, volume_step=step, trade_stops_level=stops, trade_freeze_level=0,
              currency_base="EUR", currency_profit="USD", trade_mode=trade_mode, filling_mode=flags, trade_exemode=exemode, spread=12)


SYMS = [
    spec("EURUSDm", "Forex\\Minors\\EURUSDm", 3),                          # FOK|IOC, market execution
    spec("XAUUSDm", "Metals\\XAUUSDm", 2, digits=2, point=0.01, stops=30),   # IOC only
    spec("US500m", "Indices\\US500m", 1, digits=1, point=0.1),               # FOK only
    spec("BTCUSDm", "Crypto\\BTCUSDm", 2, digits=2, point=0.01),
    spec("NOFLAGm", "Forex\\NOFLAGm", 0),                                    # nothing advertised, market execution
    spec("EXCHSTK", "Stocks\\EXCHSTK", 0, exemode=3),                        # exchange execution -> RETURN allowed
    spec("HIDDENm", "Forex\\HIDDENm", 3),
    spec("CLOSEONLYm", "Forex\\CLOSEONLYm", 3, trade_mode=3),
    spec("DISABLEDm", "Forex\\DISABLEDm", 3, trade_mode=0),
    spec("LONGONLYm", "Forex\\LONGONLYm", 3, trade_mode=1),
    spec("SHORTONLYm", "Forex\\SHORTONLYm", 3, trade_mode=2),
]


class FakeMT5:
    TIMEFRAME_M1, TIMEFRAME_M5, TIMEFRAME_M15, TIMEFRAME_M30, TIMEFRAME_H1, TIMEFRAME_H4, TIMEFRAME_D1 = 1, 5, 15, 30, 60, 240, 1440
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP, TRADE_ACTION_REMOVE = 1, 6, 8
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    ORDER_TIME_GTC = 0

    def __init__(self):
        self.init_ok = True
        self.connected = True
        self.visible = {"EURUSDm", "XAUUSDm", "US500m", "BTCUSDm", "NOFLAGm", "EXCHSTK"}
        self.selected = []
        self.sync_misses = 0               # copy_rates returns None this many times after a symbol is newly selected
        self.pos, self.ords, self.deals_, self.hist_orders = {}, {}, [], {}
        self.sent, self.checks = [], []
        self.check_rets = {}               # type_filling -> order_check retcode (default 0 = OK)
        self.mode = "done"                 # scripted order_send behaviour (entries)
        self.reject_code = 10019
        self.partial_fraction = 0.5
        self.close_mode = "ok"             # ok | ignored (DONE returned but position stays) | partial
        self.sltp_mode = "ok"              # ok | ghost (DONE returned, nothing changed)
        self.cancel_mode = "ok"            # ok | ignored
        self.n = 5000

    # ---- terminal
    def initialize(self, **kw):
        self.init_kw = kw
        return self.init_ok

    def last_error(self): return (-10003, "IPC initialize failed")
    def shutdown(self): pass
    def terminal_info(self): return NS(connected=self.connected, trade_allowed=True, dlls_allowed=False, path="C:/mt5", name="MT5", company="Exness", build=1, ping_last=5000)
    def account_info(self): return NS(login=1, server="Exness-MT5Real", currency="USD", trade_mode=2, balance=1, equity=1, margin=0, margin_free=1, margin_level=0,
                                       leverage=100, trade_allowed=True, trade_expert=True, name="n", company="c")

    # ---- symbols & data
    def symbols_get(self): return list(SYMS)

    def symbol_info(self, s):
        for x in SYMS:
            if x.name == s:
                return NS(**{**x.__dict__, "visible": s in self.visible})
        return None

    def symbol_select(self, s, on):
        self.selected.append((s, on))
        (self.visible.add if on else self.visible.discard)(s)
        if on:
            self._unsynced = self.sync_misses
        return True

    _unsynced = 0

    def copy_rates_from_pos(self, s, tf, pos, n):
        if s not in self.visible:
            return None
        if self._unsynced > 0:
            self._unsynced -= 1
            return None
        dt = np.dtype([("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("tick_volume", "i8"), ("spread", "i4"), ("real_volume", "i8")])
        a = np.zeros(n, dtype=dt)
        a["time"] = 1_700_000_000 + np.arange(n) * 900
        return a

    def symbol_info_tick(self, s): return NS(bid=1.1, ask=1.1002, time=1_700_000_000)
    def order_calc_margin(self, a, s, v, p): return 12.5

    # ---- state queries
    def positions_get(self, ticket=None, symbol=None):
        return tuple(p for p in self.pos.values() if (ticket is None or p.ticket == ticket) and (symbol is None or p.symbol == symbol))

    def orders_get(self, ticket=None, symbol=None):
        return tuple(o for o in self.ords.values() if (ticket is None or o.ticket == ticket) and (symbol is None or o.symbol == symbol))

    def history_deals_get(self, *a, position=None, ticket=None):
        return tuple(d for d in self.deals_ if (position is None or d.position_id == position) and (ticket is None or d.ticket == ticket))

    def history_orders_get(self, *a, ticket=None):
        return tuple(self.hist_orders.get(ticket, ()))

    # ---- trading
    def order_check(self, req):
        self.checks.append(req)
        return NS(retcode=self.check_rets.get(req["type_filling"], 0), comment="check")

    def _new_position(self, req, vol):
        self.n += 1
        p = NS(ticket=self.n, symbol=req["symbol"], type=req["type"], volume=vol, price_open=req["price"], sl=req["sl"], tp=req["tp"], price_current=req["price"],
               profit=0.0, swap=0.0, time=1_700_000_000, magic=req["magic"], comment=req["comment"])
        self.pos[p.ticket] = p
        self.n += 1
        self.deals_.append(NS(ticket=self.n, position_id=p.ticket, symbol=p.symbol, type=req["type"], entry=0, volume=vol, price=req["price"],
                              profit=0.0, swap=0.0, commission=0.0, time=1_700_000_000, magic=req["magic"], comment=req["comment"]))
        return p, self.n

    def order_send(self, req):
        self.sent.append(req)
        act = req["action"]
        if act == self.TRADE_ACTION_SLTP:
            p = self.pos.get(req["position"])
            if p and self.sltp_mode == "ok":
                p.sl, p.tp = req["sl"], req["tp"]
            return NS(retcode=10009, comment="Done")
        if act == self.TRADE_ACTION_REMOVE:
            if self.cancel_mode == "ok":
                self.ords.pop(req["order"], None)
            return NS(retcode=10009, comment="Done")
        if "position" in req:                                  # closing deal
            p = self.pos.get(req["position"])
            if p and self.close_mode == "ok":
                del self.pos[p.ticket]
            elif p and self.close_mode == "partial":
                p.volume = round(p.volume / 2, 8)
            return NS(retcode=10009, comment="Done", order=1, deal=1)
        m = self.mode
        if m == "none":
            return None
        if m == "reject":
            return NS(retcode=self.reject_code, comment="rejected", order=0, deal=0)
        if m in ("timeout_nofill",):
            return NS(retcode=10012, comment="timeout", order=0, deal=0)
        if m == "timeout_filled":
            self._new_position(req, req["volume"])
            return NS(retcode=10012, comment="timeout", order=0, deal=0)
        if m == "done":
            p, d = self._new_position(req, req["volume"])
            return NS(retcode=10009, comment="Done", order=p.ticket, deal=d, price=req["price"], volume=req["volume"])
        if m == "done_no_position":
            return NS(retcode=10009, comment="Done", order=77, deal=0)
        if m == "partial":
            vol = round(req["volume"] * self.partial_fraction, 8)
            p, d = self._new_position(req, vol)
            self.n += 1
            self.ords[self.n] = NS(ticket=self.n, symbol=req["symbol"], type=0, volume_current=req["volume"] - vol, price_open=req["price"], sl=0, tp=0,
                                   time_setup=0, magic=req["magic"], comment="remainder")
            return NS(retcode=10010, comment="Partial", order=p.ticket, deal=d)
        if m == "placed_fill":
            p, d = self._new_position(req, req["volume"])
            return NS(retcode=10008, comment="Placed", order=p.ticket, deal=0)
        if m in ("placed_pending", "placed_pending_stuck"):
            self.n += 1
            self.ords[self.n] = NS(ticket=self.n, symbol=req["symbol"], type=0, volume_current=req["volume"], price_open=req["price"], sl=0, tp=0,
                                   time_setup=0, magic=req["magic"], comment=req["comment"])
            if m == "placed_pending_stuck":
                self.cancel_mode = "ignored"
            return NS(retcode=10008, comment="Placed", order=self.n, deal=0)
        if m == "placed_gone":
            self.n += 1
            self.hist_orders[self.n] = (NS(state=2),)
            return NS(retcode=10008, comment="Placed", order=self.n, deal=0)
        raise AssertionError("unknown scripted mode " + m)


def req(**k):
    d = dict(symbol="EURUSDm", side="BUY", volume=0.1, price=1.1002, sl=1.095, tp=1.11, deviation=20, magic=7, comment="XT" + "a" * 40)
    d.update(k)
    return OrderRequest(**d)


def broker():
    m = FakeMT5()
    b = MT5Broker(m)
    b.poll_interval, b.poll_tries = 0.0, 3
    b.connect()
    b.symbols()
    return b, m


# ============================================================ original tests (assertions retained)
def test_connect_failure_is_explained():
    m = FakeMT5(); m.init_ok = False
    with pytest.raises(BrokerError) as e:
        MT5Broker(m).connect()
    assert "terminal" in str(e.value).lower()


def test_account_mode_mapping_and_symbol_specs():
    b, m = broker()
    assert b.account().mode == "REAL"
    sp = {s.name: s for s in b.symbols()}
    assert sp["EURUSDm"].category == "Forex" and sp["EURUSDm"].trade_mode == "FULL"
    assert sp["XAUUSDm"].trade_mode == "FULL"
    assert sp["CLOSEONLYm"].trade_mode == "CLOSEONLY"          # not tradable for entries -> scanner skips it


def test_rates_frame_shape_and_selection_of_hidden_symbol():
    b, m = broker()
    m.visible.discard("EURUSDm")
    df = b.rates("EURUSDm", 15, 50)
    assert list(df.columns) == ["time", "open", "high", "low", "close", "volume"] and len(df) == 50
    assert ("EURUSDm", True) in m.selected
    b.release_symbols(set())
    assert ("EURUSDm", False) in m.selected


def test_market_order_request_has_sl_tp_deviation_magic_and_filling():
    b, m = broker()
    r = b.send_market(req(symbol="XAUUSDm", price=2350.0, sl=2340.0, tp=2370.0))
    s = m.sent[-1]
    assert s["sl"] == 2340.0 and s["tp"] == 2370.0 and s["deviation"] == 20 and s["magic"] == 7
    assert len(s["comment"]) <= 31
    assert s["type_filling"] == m.ORDER_FILLING_IOC           # symbol flags=2 -> IOC
    assert r.ok and r.status == "FILLED"


def test_none_and_timeout_results_are_unknown_not_failed():
    b, m = broker()
    m.mode = "none"
    with pytest.raises(ResultUnknown):
        b.send_market(req())
    m.mode = "timeout_nofill"
    with pytest.raises(ResultUnknown):
        b.send_market(req())


def test_definitive_rejection_is_failure_not_unknown():
    b, m = broker()
    m.mode, m.reject_code = "reject", 10019
    r = b.send_market(req())
    assert not r.ok and r.retcode == 10019 and r.status == "REJECTED"


def test_connection_flag():
    b, m = broker()
    assert b.is_connected()
    m.connected = False
    assert not b.is_connected()


# ============================================================ DONE / PLACED / PARTIAL
def test_done_is_confirmed_from_deals_with_actual_price_and_volume():
    b, m = broker()
    r = b.send_market(req())
    assert r.ok and r.status == "FILLED" and r.volume == 0.1 and r.price == pytest.approx(1.1002) and r.ticket in m.pos
    assert len(m.sent) == 1


def test_done_without_any_visible_position_is_not_a_fill():
    b, m = broker()
    m.mode = "done_no_position"
    with pytest.raises(ResultUnknown):
        b.send_market(req())
    assert len(m.sent) == 1                                    # and it was never re-sent


def test_placed_is_not_filled_until_a_position_exists():
    b, m = broker()
    m.mode = "placed_pending"                                  # accepted, resting, never executes
    r = b.send_market(req())
    assert not r.ok and r.status == "CANCELLED" and not m.pos and not m.ords
    assert len([s for s in m.sent if s["action"] == m.TRADE_ACTION_DEAL]) == 1


def test_placed_then_filled_reports_actual_execution():
    b, m = broker()
    m.mode = "placed_fill"
    r = b.send_market(req())
    assert r.ok and r.status == "FILLED" and r.ticket in m.pos


def test_placed_ended_in_history_is_cancelled_not_filled():
    b, m = broker()
    m.mode = "placed_gone"
    r = b.send_market(req())
    assert not r.ok and r.status == "CANCELLED"


def test_placed_still_pending_and_cancel_refused_is_unknown_never_filled():
    b, m = broker()
    m.mode = "placed_pending_stuck"
    with pytest.raises(ResultUnknown):
        b.send_market(req())


def test_partial_fill_reports_actual_volume_and_cancels_remainder():
    b, m = broker()
    m.mode = "partial"
    r = b.send_market(req(volume=0.10))
    assert r.ok and r.status == "PARTIAL" and r.volume == pytest.approx(0.05) and r.requested_volume == 0.10
    assert not m.ords, "resting remainder must be cancelled so the position cannot grow after we recorded it"
    assert m.pos[r.ticket].volume == pytest.approx(0.05)


def test_timeout_but_filled_is_reconciled_without_resending():
    b, m = broker()
    m.mode = "timeout_filled"
    r = b.send_market(req())
    assert r.ok and r.status == "FILLED" and r.ticket in m.pos
    assert len([s for s in m.sent if s["action"] == m.TRADE_ACTION_DEAL]) == 1, "an uncertain order must never be resent"


def test_timeout_without_position_stays_unknown_and_is_sent_once():
    b, m = broker()
    m.mode = "timeout_nofill"
    with pytest.raises(ResultUnknown):
        b.send_market(req())
    assert len(m.sent) == 1


def test_only_real_retcode_is_a_definitive_rejection():
    """10032 is 'only real accounts allowed' - a clear refusal, not an unknown outcome."""
    b, m = broker()
    m.mode, m.reject_code = "reject", 10032
    r = b.send_market(req())
    assert not r.ok and r.status == "REJECTED"


# ============================================================ filling policy (per asset class)
@pytest.mark.parametrize("symbol,expected", [
    ("EURUSDm", m_fok := 0),       # Forex FOK|IOC -> prefers FOK for entries
    ("XAUUSDm", 1),                # Metals IOC only
    ("US500m", 0),                 # Indices FOK only
    ("BTCUSDm", 1),                # Crypto IOC only
])
def test_entry_filling_policy_follows_symbol_flags(symbol, expected):
    b, m = broker()
    r = b.check_order(req(symbol=symbol))
    assert r.ok and m.checks[-1]["type_filling"] == expected


def test_exchange_execution_allows_return_policy():
    b, m = broker()
    r = b.check_order(req(symbol="EXCHSTK"))
    assert r.ok and m.checks[-1]["type_filling"] == m.ORDER_FILLING_RETURN


def test_market_execution_never_offers_return_when_flags_advertise_something():
    b, m = broker()
    cands = [n for n, _ in b._filling_candidates(b._spec_for("EURUSDm"))]
    assert "RETURN" not in cands and cands == ["FOK", "IOC"]


def test_no_advertised_flags_lets_order_check_arbitrate_all_policies():
    b, m = broker()
    m.check_rets = {0: 10030, 1: 10030}                        # FOK and IOC rejected by the broker, RETURN accepted
    r = b.check_order(req(symbol="NOFLAGm"))
    assert r.ok and r.filling == "RETURN"
    assert [c["type_filling"] for c in m.checks] == [0, 1, 2]
    assert not m.sent, "preflight must never send an order"


def test_invalid_fill_on_first_choice_falls_back_via_preflight_only():
    b, m = broker()
    m.check_rets = {m.ORDER_FILLING_FOK: 10030}                # EURUSDm: FOK refused -> IOC
    r = b.send_market(req())
    assert r.ok and m.sent[-1]["type_filling"] == m.ORDER_FILLING_IOC
    assert len([s for s in m.sent if s["action"] == m.TRADE_ACTION_DEAL]) == 1


def test_no_supported_filling_policy_is_rejected_without_sending():
    b, m = broker()
    m.check_rets = {0: 10030, 1: 10030, 2: 10030}
    r = b.send_market(req())
    assert not r.ok and "filling" in r.message.lower() and not m.sent


def test_other_preflight_failure_is_reported_and_not_sent():
    b, m = broker()
    m.check_rets = {0: 10016, 1: 10016}                        # invalid stops
    r = b.send_market(req())
    assert not r.ok and "INVALID_STOPS" in r.message and not m.sent


def test_closing_prefers_ioc_and_uses_the_same_preflight():
    b, m = broker()
    r = b.send_market(req())
    m.checks.clear()
    c = b.close_position(r.ticket)
    assert c.ok and c.status == "FILLED" and not m.pos
    assert m.checks and m.checks[0]["type_filling"] == m.ORDER_FILLING_IOC and m.checks[0]["position"] == r.ticket
    assert m.sent[-1]["type_filling"] == m.ORDER_FILLING_IOC


def test_close_unsupported_policy_falls_back_through_preflight():
    b, m = broker()
    r = b.send_market(req())
    m.check_rets = {m.ORDER_FILLING_IOC: 10030}
    c = b.close_position(r.ticket)
    assert c.ok and m.sent[-1]["type_filling"] == m.ORDER_FILLING_FOK


# ============================================================ confirmation of management actions
def test_close_not_confirmed_when_position_still_open():
    b, m = broker()
    r = b.send_market(req())
    m.close_mode = "ignored"
    c = b.close_position(r.ticket)
    assert not c.ok and "NOT confirmed" in c.message and r.ticket in m.pos


def test_partial_close_is_reported_as_partial():
    b, m = broker()
    r = b.send_market(req())
    m.close_mode = "partial"
    c = b.close_position(r.ticket)
    assert c.ok and c.status == "PARTIAL"


def test_close_of_missing_position_is_not_a_success():
    b, m = broker()
    assert not b.close_position(424242).ok


def test_sltp_modification_confirmed_only_when_visible_on_position():
    b, m = broker()
    r = b.send_market(req())
    ok = b.modify_sltp(r.ticket, 1.1002, 1.11)
    assert ok.ok and m.pos[r.ticket].sl == 1.1002
    m.sltp_mode = "ghost"                                      # terminal says DONE but nothing changed
    bad = b.modify_sltp(r.ticket, 1.1050, 1.11)
    assert not bad.ok and "not visible" in bad.message


def test_cancel_confirmed_against_open_orders():
    b, m = broker()
    m.n += 1
    m.ords[m.n] = NS(ticket=m.n, symbol="EURUSDm", type=2, volume_current=0.1, price_open=1.0, sl=0, tp=0, time_setup=0, magic=7, comment="x")
    t = m.n
    assert b.cancel_order(t).ok and t not in m.ords
    m.n += 1
    m.ords[m.n] = NS(ticket=m.n, symbol="EURUSDm", type=2, volume_current=0.1, price_open=1.0, sl=0, tp=0, time_setup=0, magic=7, comment="x")
    m.cancel_mode = "ignored"
    assert not b.cancel_order(m.n).ok


# ============================================================ symbol discovery
def test_symbols_returns_everything_with_real_trade_modes_and_exec_modes():
    b, m = broker()
    sp = {s.name: s for s in b.symbols()}
    assert len(sp) == len(SYMS)
    assert {n: s.trade_mode for n, s in sp.items() if n.endswith("ONLYm") or n == "DISABLEDm"} == {
        "CLOSEONLYm": "CLOSEONLY", "DISABLEDm": "DISABLED", "LONGONLYm": "LONGONLY", "SHORTONLYm": "SHORTONLY"}
    assert sp["EXCHSTK"].exec_mode == "EXCHANGE" and sp["EURUSDm"].exec_mode == "MARKET"
    assert "HIDDENm" in sp                                     # not in Market Watch, still discovered


def test_hidden_symbol_is_selected_waits_for_sync_and_released():
    b, m = broker()
    m.sync_misses = 2
    df = b.rates("HIDDENm", 15, 20)
    assert len(df) == 20 and ("HIDDENm", True) in m.selected
    b.release_symbol("HIDDENm")
    assert ("HIDDENm", False) in m.selected and "HIDDENm" not in m.visible


def test_visible_symbol_is_never_deselected_by_us():
    b, m = broker()
    b.rates("EURUSDm", 15, 20)
    b.release_symbol("EURUSDm")
    assert ("EURUSDm", False) not in m.selected


def test_fresh_symbol_spec_reflects_terminal_changes():
    b, m = broker()
    assert b.symbol_spec("EURUSDm").volume_step == 0.01
    SYMS[0].volume_step = 0.1
    try:
        assert b.symbol_spec("EURUSDm").volume_step == 0.1
    finally:
        SYMS[0].volume_step = 0.01
