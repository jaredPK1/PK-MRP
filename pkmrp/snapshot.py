"""The planning run, frozen to JSON for the web app.

`pkmrp run` writes data/latest.json and data/history/<date>.json; pages read
them, so a page never waits on MAX. History is what makes progress visible
("6 buys had a PO go in since yesterday").

Interim: these files live in the app's data volume until the mrp_* tables
exist in PK_Ops (DBA script), at which point the Decision Ledger takes over.
"""

import json
import os
import tempfile
from collections import Counter
from datetime import date, datetime

import pandas as pd

from .core import safety as safety_mod
from .core.analytics import breakdown, trend_point
from .core.order_qty import size_all
from .core.excess import excess
from .core.overbuy import overbuys
from .core.params import purlt_proposals
from .core.quotes import current_quotes
from .core.rank import buy_list
from .core.story import build_story
from .core.vendor_order import recent_open_pos, vendor_plan

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.getcwd(), "data"))


def _iso(v):
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def _iso_deep(v):
    """Dates to ISO strings, all the way down."""
    if isinstance(v, dict):
        return {k: _iso_deep(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_iso_deep(x) for x in v]
    return _iso(v)


def so_lines_meta(so_df, settings):
    """{so: {'customer', 'value' (USD), 'lines': {line: ship date}}} for stories."""
    values, customers = so_rollups(so_df)
    out = {}
    col = settings.demand_date
    for r in so_df.itertuples(index=False):
        m = out.setdefault(
            r.so,
            {
                "customer": customers.get(r.so, ""),
                "value": round(values.get(r.so, 0.0), 2),
                "lines": {},
            },
        )
        due = getattr(r, col, None)
        due = due if due == due else r.cur_due
        if due is not None and due == due:
            m["lines"][r.line] = due.date() if hasattr(due, "date") else due
    return out


def so_rollups(so_df):
    """({so: open value in USD}, {so: customer}). Non-USD orders count 0 until
    the exchange-rate convention is confirmed, rather than adding yen to dollars."""
    values, customers = Counter(), {}
    for r in so_df.itertuples(index=False):
        customers[r.so] = r.customer
        cur = (r.currency or "").upper()
        price = r.unit_price if r.unit_price == r.unit_price else 0.0
        if cur in ("", "USD", "US$", "$"):
            values[r.so] += float(price or 0) * float(r.qty_due or 0)
    return dict(values), customers


def build(run, so_df):
    res, today = run["result"], run["today"]
    so_values, so_customers = so_rollups(so_df)
    everything = run["settings"].buy_everything
    buys = buy_list(
        res.planned,
        run["parts"],
        run["lead_times"],
        so_values,
        so_customers,
        today,
        vendor_name=run.get("vendor_name"),
        exclude=frozenset(run.get("shelf") or ()),
        critical=frozenset(run.get("critical") or ()),
        demands=res.demands,
        horizon_workdays=None if everything else 5,
    )
    by_kind = Counter(e.kind for e in res.exceptions)
    so_meta = so_lines_meta(run["so_lines"], run["settings"])
    receipts_by_part = {}
    for r in run["receipts"]:
        receipts_by_part.setdefault(r.part, []).append((r.date, r.qty, r.ref))
    parts = run["parts"]

    def describe(p):
        return parts[p].description if p in parts else ""

    late_by_part = Counter(e.part for e in res.exceptions if e.kind == "late_to_place")
    committed = {r["part"] for r in run.get("segments") or [] if r["segment"] == "committed"}
    size_all(
        buys,
        res.planned,
        res.demands,
        parts,
        run["open_pos"],
        committed,
        run["settings"],
        today,
        breaks=_breaks_by_vendor_name(run.get("price_breaks"), run.get("vendor_names_by_id") or {}),
        quotes=current_quotes(today),
    )
    # a machine-shop safety-stock top-up waiting for the part's next booked
    # buy: off the buy lists and vendor orders, shown on Safety stock
    held = [b for b in buys if b["sizing"]["policy"] == "hold"]
    buys = [b for b in buys if b["sizing"]["policy"] != "hold"]
    for b in buys:
        part = b["part"]
        sz = b["sizing"]
        b["story"] = _iso_deep(
            build_story(
                part,
                res.demands.get(part, []),
                receipts_by_part.get(part, []),
                run["stock"].get(part, 0.0),
                b["qty"],
                b["lead_days"],
                b["lead_source"],
                b["vendor"],
                today,
                describe,
                so_meta,
                later_buys=[(sz["later_place_by"], sz["later_qty"])] if sz["later_qty"] else [],
            )
        )
        b["late_lines"] = late_by_part.get(part, 0)
        b["pegs"] = [
            {"ref": p.ref, "root": p.root_part}
            for o in res.planned
            if o.part == part and o.kind == "buy"
            for p in o.pegs
        ][:60]
    # No PO ever, no approved vendor, no store in the description: the dates
    # rest on MAX's default lead time and nobody can place it yet. A buyer
    # quotes these; they don't belong in the ranked list.
    needs_source = [b for b in buys if not b["vendor"]]
    buys = [b for b in buys if b["vendor"]]
    for i, b in enumerate(buys, 1):
        b["rank"] = i
    needs_source.sort(key=lambda b: (-b["order_value"], b["need_by"], b["part"]))
    for b in buys + needs_source:
        j = res.safety.get(b["part"])
        if j:
            b["ss_judge"] = {k: j[k] for k in ("ss", "use", "verdict", "why", "months")}
    safety_summary = safety_mod.summary(res.safety, parts, buys + needs_source,
                                        run.get("vendor_name") or {})
    run["safety_summary"] = safety_summary  # the full list: written by the caller
    run["excess"] = excess(
        res.demands, run["stock"], run["parts"], run.get("segments") or [],
        run.get("committed_plans") or [], res.usage, run["settings"],
        safety_floor={p: j["use"] for p, j in res.safety.items() if j["use"] > 0},
    )  # rows written by the caller, like safety stock
    unscheduled = run["worklists"]["unscheduled"]
    # due inside five working days, so the counts and trends keep their meaning
    # when the list holds the whole backlog
    now = [b for b in buys if b["due_now"]]
    now_sos = {so for b in now for so in b["now_orders"]}
    shelf_spend = sum(c["spend"] for c in run.get("shelf_orders") or [])
    segments = run.get("segments") or []
    seg_counts = Counter(r["segment"] for r in segments)
    params = purlt_proposals(run["parts"], run["lead_times"], segments)
    names = run.get("vendor_name") or {}
    for r in params:
        r["vendor"] = names.get(r["part"], r["vendor"])
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": today.isoformat(),
        "mode": "shadow",
        "buy_mode": "everything" if everything else "paced",
        "counts": run["counts"],
        "timings": run["timings"],
        "exceptions": dict(by_kind),
        "headline": {
            # order-driven buys; safety-stock-only ones are counted apart
            "buy_now": sum(1 for b in now if not b.get("ss_only") or b.get("critical")),
            "ss_buys": sum(1 for b in buys if b.get("ss_only") and not b.get("critical")),
            "late": sum(1 for b in buys if b["days_late"] > 0),
            "orders_waiting": len(now_sos),
            "order_value_waiting": round(sum(so_values.get(so, 0) for so in now_sos), 2),
            # the whole list: ranked buys, no-vendor parts and shelf carts
            "all_parts": len(buys) + len(needs_source)
            + sum(c["lines"] for c in run.get("shelf_orders") or []),
            "all_spend": round(sum(b["spend"] for b in buys + needs_source) + shelf_spend, 2),
            "all_no_cost": sum(1 for b in buys + needs_source if not b["unit_cost"]),
            "expedites": by_kind.get("expedite_open_po", 0),
            "push_outs": by_kind.get("push_out_open_po", 0),
            "cancel_candidates": by_kind.get("cancel_candidate", 0),
            "beyond_backlog": by_kind.get("beyond_backlog", 0),
            "unscheduled_lines": len(unscheduled),
            "unplannable_lines": len(run["worklists"]["unplannable"]),
            "load_slotted": len((run.get("load_slots") or {}).get("placed", [])),
            "consigned_pairs": run["counts"].get("consigned_pairs", 0),
            "committed": seg_counts.get("committed", 0),
            "unproven_long": seg_counts.get("unproven_long", 0),
            "lead_time_fixes": len(params),
            "needs_source": len(needs_source),
        },
        "buys": [{k: _iso(v) for k, v in b.items()} for b in buys],
        "ss_held": [_iso_deep(_held_row(b)) for b in held],
        "needs_source": [{k: _iso(v) for k, v in b.items()} for b in needs_source],
        "segments": [r for r in segments if r["segment"] != "order_driven"],
        "segment_counts": dict(seg_counts),
        "params": params,
        "committed_plans": [_iso_deep(cp) for cp in run.get("committed_plans", [])],
        "pipeline": _iso_deep(run.get("pipeline") or {"status": "off"}),
        "shelf_orders": _iso_deep(run.get("shelf_orders") or []),
        # USD value of each open SO a buy holds up, so counts across buys
        # can add orders once (Analytics, the Decision Ledger's why)
        "so_values": {
            so: round(so_values.get(so, 0.0), 2) for b in buys for so in b["sales_orders"]
        },
        "analytics": {
            "vendor_delivery": run.get("vendor_delivery") or {},
            "breakdown": breakdown([{k: _iso(v) for k, v in b.items()} for b in now], so_values),
        },
        "vendor_plan": _iso_deep(
            vendor_plan(
                res.planned,
                run["parts"],
                run.get("vendor_name") or {},
                run.get("vendor_part") or {},
                so_values,
                so_customers,
                today,
                sized={b["part"]: (b["qty"], b["sizing"].get("included") or 0) for b in buys},
                held={b["part"]: b["sizing"]["hold"]["ss_qty"] for b in held},
                horizon_workdays=None if everything else 60,
            )
        ),
        "vendor_pos": _iso_deep(
            recent_open_pos(run["open_pos"], run.get("vendor_names_by_id") or {}, today)
        ),
        "vendor_prices": _vendor_price_summary(run.get("vendor_prices")),
        "ecn": _ecn(run, buys, needs_source),
        "replaced": _iso_deep(run.get("replaced") or {}),
        "fix_max": _iso_deep(run.get("fix_max") or {"status": "off"}),
        "type_fixes": run.get("type_fixes") or [],
        "load_slots": _iso_deep(run.get("load_slots") or {}),
        # open POs placed in the last 60 days, by part: lets a Done's PO
        # number be matched to MAX
        "recent_po_parts": _recent_po_parts(run["open_pos"], today),
        "overbuys": _iso_deep(
            overbuys(
                [e for e in res.exceptions if e.part not in (run.get("shelf") or {})],
                run["open_pos"],
                res.demands,
                {p: q for p, q in run["stock"].items() if p not in (run.get("shelf") or {})},
                run["parts"],
                run.get("segments", []),
                run.get("vendor_name") or {},
                today,
                safety_floor={p: j["use"] for p, j in res.safety.items() if j["use"] > 0},
            )
        ),
        "safety_stock": {k: v for k, v in safety_summary.items() if k != "rows"},
        "excess": run["excess"]["totals"],
    }


def _held_row(b):
    h = b["sizing"]["hold"]
    return {
        "part": b["part"],
        "description": b["description"],
        "buyer": b["buyer"],
        "vendor": b["vendor"],
        "unit_cost": b["unit_cost"],
        "ss_qty": h["ss_qty"],
        "safety_stock": b.get("safety_stock") or 0.0,
        "next_place_by": h["place_by"],
        "next_qty": h["qty"],
        "why": b["sizing"]["why"],
    }


def write_safety(data):
    _write_json("safety_stock.json", data)


def write_excess(data):
    _write_json("excess.json", data)


def _vendor_price_summary(vp):
    """The headline and top alerts; the full drill-down is vendor_prices.json."""
    if not vp:
        return {"status": "off"}
    return _iso_deep(
        {
            "status": "ok",
            "change_12m": vp["overall"]["change_12m"],
            "extra_12m": vp["overall"]["extra_12m"],
            "alert_counts": vp["alert_counts"],
            "alerts": len(vp["alerts"]),
            "impact": round(sum(a["impact"] for a in vp["alerts"]), 2),
            "top": vp["alerts"][:5],
        }
    )


def _write_json(name, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(_iso_deep(data), fh, separators=(",", ":"), default=str)
    os.replace(tmp, os.path.join(DATA_DIR, name))


_json_cache = {}


def load_json(name):
    """A data file, re-read only when it changes; None if it isn't there."""
    path = os.path.join(DATA_DIR, name)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _json_cache.get(name)
    if not hit or hit[0] != mtime:
        with open(path, encoding="utf-8") as fh:
            hit = _json_cache[name] = (mtime, json.load(fh))
    return hit[1]


def add_sourcing(run, snap):
    """Sourcing ideas -> data/sourcing.json; a summary for the snapshot. Never
    fails the plan."""
    from .core import sourcing

    try:
        data = sourcing.build(
            run["vendor_prices"],
            (run.get("vendor_delivery") or {}).get("vendors", []),
            run["dmrs"],
            run["price_breaks"],
            run["make_costs"],
            run["wo_builds"],
            snap.get("buys") or [],
            run["parts"],
            run["bom_all"],
            run["result"].demands,
            run.get("vendor_names_by_id") or {},
            run["today"],
        )
        _write_json("sourcing.json", data)
        return _iso_deep({"status": "ok", "counts": data["counts"], "savings": data["savings"],
                          "ideas": len(data["ideas"]), "top": data["ideas"][:5]})
    except Exception as exc:  # noqa: BLE001 -- the plan still publishes
        return {"status": "error", "error": str(exc)[:300]}


def _breaks_by_vendor_name(breaks, names):
    """{(part, vendor name): [(qty, unit price)]} from Part_Vendor's quoted
    breaks; buys carry the vendor's name, not its id."""
    out = {}
    if breaks is None:
        return out
    for r in breaks.itertuples(index=False):
        name = names.get(r.vendor_id)
        if not name:
            continue
        for q, c in ((r.break1, r.cost1), (r.break2, r.cost2), (r.break3, r.cost3)):
            if q and q == q and c and c == c and q > 0 and c > 0:
                out.setdefault((r.part, name), []).append((float(q), float(c)))
    return out


def add_research(run, snap):
    """Distributor checks, the purchasing mailbox and vendor news, each on its
    own interval and only where its keys are set (integrations/research.py).
    The EOL watch list is rebuilt from whatever has been collected."""
    try:
        from .integrations import research

        return _iso_deep(research.tick(run, snap, DATA_DIR))
    except Exception as exc:  # noqa: BLE001 -- the plan still publishes
        return {"status": "error", "error": str(exc)[:300]}


def write_vendor_prices(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".vp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(_iso_deep(data), fh, separators=(",", ":"), default=str)
    os.replace(tmp, os.path.join(DATA_DIR, "vendor_prices.json"))


_vp_cache = {"mtime": None, "data": None}


def load_vendor_prices():
    """The vendor price data, re-read only when the file changes."""
    path = os.path.join(DATA_DIR, "vendor_prices.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _vp_cache["mtime"] != mtime:
        with open(path, encoding="utf-8") as fh:
            _vp_cache.update(mtime=mtime, data=json.load(fh))
    return _vp_cache["data"]


def _ecn(run, buys, needs_source):
    """ECN facts for the parts this plan touches, and buys of obsoleted parts."""
    from .core.ecn import by_part, obsolete_buys

    src = run.get("ecn") or {"status": "off"}
    if src.get("status") != "ok":
        return {k: v for k, v in src.items() if k != "rows"}
    res = run["result"]
    keep = set(res.demands) | {p for p, q in run["stock"].items() if q} | set(run["open_pos"]["part"])
    keep |= {cp["part"] for cp in run.get("committed_plans", [])}
    parts = by_part(src["rows"], keep)
    flat = [{k: _iso(v) for k, v in b.items()} for b in buys + needs_source]
    return {
        "status": "ok",
        "parts": parts,
        "obsolete_buys": obsolete_buys(flat, parts),
        "open_parts": sum(1 for v in parts.values() if v["open"]),
        "obsolete_parts": sum(1 for v in parts.values() if v["obsolete"]),
    }


def _recent_po_parts(open_pos, today, days=60):
    out = {}
    cutoff = pd.Timestamp(today) - pd.Timedelta(days=days)
    for r in open_pos.itertuples(index=False):
        if r.created == r.created and r.created >= cutoff:
            out.setdefault(r.part, []).append([r.po, r.created.date().isoformat(), float(r.qty_due)])
    return out


def write(snap):
    os.makedirs(os.path.join(DATA_DIR, "history"), exist_ok=True)
    payload = json.dumps(snap, default=str, separators=(",", ":"))
    for path in (
        os.path.join(DATA_DIR, "latest.json"),
        os.path.join(DATA_DIR, "history", f"{snap['today']}.json"),
    ):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".snap-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    _add_trend(snap)


def _add_trend(snap):
    """data/trend.json: {day: headline numbers}, the last plan of each day.
    Started from the history snapshots when it doesn't exist yet."""
    path = os.path.join(DATA_DIR, "trend.json")
    trend = load_trend()
    if not trend:
        hist = os.path.join(DATA_DIR, "history")
        for f in sorted(os.listdir(hist)):
            if f.endswith(".json") and f[:-5] != snap["today"]:
                try:
                    with open(os.path.join(hist, f), encoding="utf-8") as fh:
                        trend[f[:-5]] = trend_point(json.load(fh))
                except (OSError, ValueError):
                    continue
    trend[snap["today"]] = trend_point(snap)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".trend-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(trend, fh, sort_keys=True)
    os.replace(tmp, path)


def load_trend():
    try:
        with open(os.path.join(DATA_DIR, "trend.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def load_latest():
    try:
        with open(os.path.join(DATA_DIR, "latest.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_audit_state():
    try:
        with open(os.path.join(DATA_DIR, "audit_state.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def write_audit_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".audit-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(_iso_deep(state), fh, separators=(",", ":"), default=str)
    os.replace(tmp, os.path.join(DATA_DIR, "audit_state.json"))


def add_audit(snap, run):
    """Run the decision check against the last run's state; never fail the plan."""
    from .core.audit import run_audit

    try:
        parts = run["parts"]
        audit, state = run_audit(
            snap,
            load_audit_state(),
            run["open_pos"],
            run["today"],
            datetime.now(),
            shelf=frozenset(run.get("shelf") or ()),
            descriptions={p: parts[p].description for p in set(run["open_pos"]["part"]) if p in parts},
        )
        snap["audit"] = _iso_deep(audit)
        write_audit_state(state)
    except Exception as exc:  # noqa: BLE001 -- the plan still publishes
        snap["audit"] = {"error": str(exc)[:300], "counts": {}, "findings": [], "trend": []}


def load_previous(today_iso):
    """The most recent history snapshot from before today, or None."""
    hist = os.path.join(DATA_DIR, "history")
    try:
        days = sorted(f[:-5] for f in os.listdir(hist) if f.endswith(".json"))
    except OSError:
        return None
    earlier = [d for d in days if d < today_iso]
    if not earlier:
        return None
    try:
        with open(os.path.join(hist, earlier[-1] + ".json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def progress(latest, previous):
    """What changed since the previous run -- the 'feel it' numbers.

    Only a buy that left the list because a PO for it went into MAX since the
    previous run is credited. A buy can also leave because the plan changed
    (orders re-dated, Load Plan slotting, settings, stock found) -- nobody did
    that work, so it is counted apart and never praised. Jared (2026-11-03):
    "I don't want it to give anyone credit for tweaks I am making". Order value
    counts each order once, not once per buy it feeds.
    """
    if not latest or not previous:
        return None
    now = {b["part"] for b in latest["buys"]}
    before = {b["part"]: b for b in previous["buys"]}
    gone = [before[p] for p in before if p not in now]
    since = previous["today"]
    recent = latest.get("recent_po_parts") or {}

    def new_po(part):
        return any(str(x[1])[:10] >= since for x in recent.get(part, ()))

    cleared = [b for b in gone if new_po(b["part"])]
    cleared.sort(key=lambda b: -b.get("order_value", 0))
    values = previous.get("so_values") or {}
    sos = {so for b in cleared for so in b.get("sales_orders", ())}
    return {
        "since": since,
        "cleared": len(cleared),
        "cleared_value": round(sum(values.get(so, 0.0) for so in sos), 2),
        "cleared_parts": [b["part"] for b in cleared[:8]],
        "moved": len(gone) - len(cleared),
        "new": len(now - set(before)),
    }


# ── Promise check data ──────────────────────────────────────────────────
# Firm supply timelines, the BOM, part basics and lead times: everything
# core/atp.py needs, so the Promise page answers in milliseconds without MAX.


def build_atp(run):
    from .core.atp import timelines

    lead = run["lead_times"]
    parts = run["parts"]
    return {
        "today": run["today"].isoformat(),
        "timelines": {
            p: [start, [[_iso(d), q] for d, q in ev]]
            for p, (start, ev) in timelines(run["result"].ledger).items()
        },
        "children": run["children"],
        "parts": {
            p: [v.type, v.description, v.mfg_lt, v.purchase_lt, v.unit_cost]
            for p, v in parts.items()
            if v.type in ("A", "B")
        },
        "lead": {p: s["median"] for p, s in lead.items()},
    }


def _day(v):
    """A pandas date (Timestamp or NaT) as 'YYYY-MM-DD', or None."""
    try:
        return v.date().isoformat() if v == v and v is not None else None
    except (AttributeError, ValueError):
        return _iso(v)


def build_part_plans(run):
    """{today, parts: {part: rows}} for the part lookup: PK-MRP's ledger and
    planned orders and MAX's own MRP (planned orders, demand by source,
    action messages), for every part either side has anything on."""
    res = run["result"]
    parts = run["parts"]
    lead = run["lead_times"]
    vendor = run.get("vendor_name") or {}
    out = {}

    def row(p):
        if p not in out:
            v = parts.get(p)
            j = res.safety.get(p) or {}
            out[p] = {
                "info": {
                    "description": v.description if v else "",
                    "type": v.type if v else "",
                    "buyer": v.buyer if v else "",
                    "vendor": vendor.get(p, ""),
                    "lead_days": (lead.get(p) or {}).get("median") or (v.purchase_lt if v else 0),
                    "unit_cost": float(v.unit_cost) if v else 0.0,
                    "max_ss": float(v.safety_stock) if v else 0.0,
                    "pk_ss": j.get("use"),
                    "min_qty": v.min_qty if v else 0.0,
                    "mult_qty": v.mult_qty if v else 0.0,
                },
                "pk": [],
                "pk_buys": [],
                "max_pl": [],
                "max_dem": [],
                "max_act": [],
            }
        return out[p]

    for p, entries in res.ledger.items():
        row(p)["pk"] = [[_iso(d), round(q, 4), k, r] for d, q, k, r in entries]
    for o in res.planned:
        row(o.part)["pk_buys"].append(
            [_iso(o.place_by), _iso(o.need_by), round(o.qty, 4), o.kind, o.reason, bool(o.late),
             [pg.ref for pg in o.pegs[:4]]]
        )
    mx = run.get("max_mrp") or {}
    if mx.get("planned") is not None:
        for r in mx["planned"].itertuples(index=False):
            row(r.part)["max_pl"].append([_day(r.due), r.qty, r.ord, r.reference])
    if mx.get("demand") is not None:
        for r in mx["demand"].itertuples(index=False):
            row(r.part)["max_dem"].append([_day(r.due), r.qty, r.source, r.ord, r.parent, r.reference])
    if mx.get("actions") is not None:
        for r in mx["actions"].itertuples(index=False):
            row(r.part)["max_act"].append([_day(r.due), _day(r.resched), r.message, r.ord, r.order_type, r.qty])
    for e in out.values():
        for k in ("max_pl", "max_dem", "max_act"):
            e[k].sort(key=lambda x: x[0] or "")
    return {
        "today": run["today"].isoformat(),
        "max_status": "ok" if mx else "unavailable",
        "max_run": next(
            (_day(r.run_date) for r in mx["actions"].head(1).itertuples(index=False)), None
        ) if mx.get("actions") is not None and len(mx["actions"]) else None,
        "parts": out,
    }


def write_part_plans(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "part_plans.json")
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".part-plans-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"), default=str)
    os.replace(tmp, path)


_part_plans_cache = {"mtime": None, "data": None}


def load_part_plans():
    """The part lookup data, re-read only when the file changes."""
    path = os.path.join(DATA_DIR, "part_plans.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _part_plans_cache["mtime"] != mtime:
        with open(path, encoding="utf-8") as fh:
            _part_plans_cache.update(mtime=mtime, data=json.load(fh))
    return _part_plans_cache["data"]


def write_atp(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "atp.json")
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix=".atp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"), default=str)
    os.replace(tmp, path)


_atp_cache = {"mtime": None, "data": None}


def load_atp():
    """The promise-check data, re-read only when the file changes."""
    path = os.path.join(DATA_DIR, "atp.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _atp_cache["mtime"] != mtime:
        with open(path, encoding="utf-8") as fh:
            _atp_cache.update(mtime=mtime, data=json.load(fh))
    return _atp_cache["data"]
