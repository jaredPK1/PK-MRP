"""Buying everything now: the whole backlog plus safety stock, on every list."""

from dataclasses import replace
from datetime import date, datetime, timedelta

import pandas as pd

from pkmrp.core.audit import run_audit
from pkmrp.core.netting import Demand, Part, Peg, plan
from pkmrp.core.order_qty import size_all
from pkmrp.core.rank import buy_list, sort_key
from pkmrp.core.settings import PlanSettings
from pkmrp.core.vendor_order import vendor_plan, window

S = PlanSettings()
TODAY = date(2026, 12, 29)
NO_POS = pd.DataFrame(columns=["part", "po", "created", "qty_due", "buyer"])


def _part(p, ss=0.0, mult=0.0):
    return Part(p, "B", p, 20, 0, 0, mult, 10.0, "", 100, safety_stock=ss)


def _need(p, so, days, qty):
    peg = Peg("so", f"SO {so}/01", p, (p,))
    return Demand(p, TODAY + timedelta(days=days), qty, (peg,), "so")


def _run(parts, demands, usage=None, settings=S, vendor="DUYCK MACHINE"):
    parts = {p.part: p for p in parts}
    r = plan(parts, {}, demands, {}, [], settings, TODAY, usage=usage or {})
    values = {"1": 500.0, "2": 90000.0}
    names = dict.fromkeys(parts, vendor)
    buys = buy_list(r.planned, parts, {}, values, {}, TODAY, vendor_name=names, demands=r.demands,
                    horizon_workdays=None if settings.buy_everything else 5)
    size_all(buys, r.planned, r.demands, parts, NO_POS, set(), settings, TODAY)
    return parts, r, {b["part"]: b for b in buys}, names


def test_quantity_is_every_booked_need_plus_safety_stock():
    demands = [_need("A", "1", 10, 5), _need("A", "2", 700, 40)]
    _, _, buys, _ = _run([_part("A", ss=3)], demands, usage={"A": (60, 60, TODAY)})
    a = buys["A"]
    assert (a["qty"], a["ss_qty"], a["spend"]) == (48, 3, 480.0)
    assert a["sizing"]["policy"] == "backlog" and a["sizing"]["later_qty"] == 0


def test_paced_buying_still_works_when_switched_back():
    demands = [_need("A", "1", 10, 5), _need("B", "2", 700, 40)]
    _, _, buys, _ = _run([_part("A"), _part("B")], demands,
                         settings=replace(S, buy_everything=False))
    assert set(buys) == {"A"}


def test_order_multiples_are_not_undercounted():
    # 60 + 60 in hundreds is 200: the first buy's 40 spare covers part of the second
    demands = [_need("A", "1", 10, 60), _need("A", "2", 300, 60)]
    _, _, buys, _ = _run([_part("A", mult=100)], demands)
    assert buys["A"]["qty"] == 200


def test_urgent_parts_stay_first_and_later_value_does_not_jump_the_line():
    demands = [
        _need("LATER", "2", 500, 1),
        _need("LATE", "1", 5, 1),
        _need("SOON", "1", 33, 1),
        _need("SOON", "2", 500, 1),
    ]
    _, _, buys, _ = _run([_part("LATER"), _part("LATE"), _part("SOON")], demands)
    assert [b["part"] for b in sorted(buys.values(), key=sort_key)] == ["LATE", "SOON", "LATER"]
    assert buys["SOON"]["now_orders"] == ["1"] and buys["SOON"]["orders"] == 2
    assert not buys["LATER"]["due_now"]


def test_a_top_up_does_not_make_a_far_off_need_look_urgent():
    parts, r, buys, names = _run([_part("A", ss=3)], [_need("A", "2", 400, 40)],
                                 usage={"A": (60, 60, TODAY)})
    a = buys["A"]
    assert not a["due_now"] and a["place_by"] > TODAY + timedelta(days=300)
    vp = vendor_plan(r.planned, parts, names, {}, {}, {}, TODAY, horizon_workdays=None,
                     sized={"A": (a["qty"], a["sizing"]["included"])})
    (line,) = window(vp["DUYCK MACHINE"], TODAY, date.max, TODAY + timedelta(days=7))
    assert (line["qty"], line["place_by"], line["speed"]) == (43, a["place_by"], "later")


def test_machine_shop_top_up_is_bought_not_held():
    _, _, buys, _ = _run([_part("A", ss=3)], [], usage={"A": (60, 60, TODAY)})
    assert buys["A"]["qty"] == 3 and buys["A"]["ss_only"]
    assert "No booked order is short" in buys["A"]["sizing"]["why"]


def test_switching_modes_does_not_flag_every_buy_as_changed():
    pos = pd.DataFrame(columns=["part", "po", "line", "created", "qty_due", "buyer", "qty_ordered"])
    old = {"buys": {"A": {"first_seen": "2026-12-28T08:00", "last_seen": "2026-12-28T08:00",
                          "qty": 5, "need_by": "2027-03-01"}}}
    buy = {"part": "A", "qty": 500, "need_by": "2027-01-10", "description": ""}
    now = datetime(2026, 12, 29, 9, 0)
    snap = {"buys": [dict(buy)], "buy_mode": "everything"}
    audit, state = run_audit(snap, old, pos, TODAY, now)
    assert not audit["counts"].get("jumped") and "changed" not in snap["buys"][0]
    snap = {"buys": [dict(buy, qty=5000)], "buy_mode": "everything"}
    audit, _ = run_audit(snap, state, pos, TODAY, now)
    assert audit["counts"]["jumped"] == 1  # a real swing is still caught
