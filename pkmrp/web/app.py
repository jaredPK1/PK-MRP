"""PK-MRP web app. Reads the snapshot `pkmrp run` writes; never queries MAX.
The one thing it writes is PK-MRP's own settings in PK_Ops: the Pipeline
page's confirmed SKU -> part map (editing role), and overbuys people cleared
with a reason and notes on parts (anyone signed in)."""

import json
import os
import re
from urllib.parse import quote
from datetime import date, datetime

from flask import Flask, abort, g, redirect, render_template, request, url_for

from .. import snapshot
from . import voice
from .whats_new import WHATS_NEW


def _first_name(email):
    local = (email or "").split("@", 1)[0]
    return local.split(".")[0].capitalize() if local else "there"


def _money(v):
    v = float(v or 0)
    if v < 0:
        return "\u2212" + _money(-v)
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    if v >= 10_000:
        return f"${v / 1_000:.0f}K"
    if v >= 1_000:
        return f"${v / 1_000:.1f}K"
    return f"${v:,.0f}"


def _when(place_by, today):
    """A friendly chip for a place-by date: (text, tone)."""
    d = date.fromisoformat(place_by) if isinstance(place_by, str) else place_by
    days = (d - today).days
    if days < -13:
        return f"{-days // 7} weeks late", "late"
    if days < -1:
        return f"{-days} days late", "late"
    if days == -1:
        return "1 day late", "late"
    if days == 0:
        return "Place today", "today"
    return f"By {d:%a %-d %b}", "soon"


def _buy_when(b, today):
    """The place-by chip for a buy. A critical part's safety-stock-only buy is
    dated today, but no order is waiting on it: "Place today" read as an
    emergency next to the orders it protects."""
    if b.get("critical") and b.get("ss_only"):
        return "Restore safety stock", "soon"
    return _when(b["place_by"], today)


def _money2(v):
    """A unit price: cents, or four places under a dollar."""
    v = float(v or 0)
    if abs(v) < 1:
        return f"${v:,.4f}"
    return f"${v:,.2f}"


def _qty(v):
    v = float(v or 0)
    return f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"


def _nice_date(v, weekday=True):
    """'2026-12-09' -> 'Wed 9 Dec' (with the year when it isn't this year);
    weekday=False -> '9 Dec', for tight tables."""
    if not v:
        return ""
    d = date.fromisoformat(v) if isinstance(v, str) else v
    # non-breaking spaces: a date never splits across lines in a table
    out = (f"{d:%a} " if weekday else "") + f"{d.day} {d:%b}"
    out += f" {d.year}" if d.year != date.today().year else ""
    return out.replace(" ", "\u00a0")


def _month_name(v):
    d = date.fromisoformat(v) if isinstance(v, str) else v
    return f"{d:%b}" + (f" {d.year}" if d.year != date.today().year else "")


def _wdays(v):
    """Working days with weeks alongside: 261 -> '261 working days (~52 wks)'."""
    v = float(v or 0)
    return f"{v:.0f} working days (~{max(v / 5, 1):.0f} wks)" if v else ""


def _lead_words(source):
    """'realized (3 lines)' -> 'from its last 3 orders'; 'PURLT_01' -> 'MAX's lead time'."""
    s = source or ""
    if s.startswith("realized"):
        m = re.match(r"realized \((\d+) lines?(?: since (\d{4}))?\)", s)
        if not m:
            return "from its order history"
        n, since = m.groups()
        return f"from its last {n} orders" + (f", back to {since}" if since else "")
    if s.startswith("PURLT"):
        return "MAX's lead time (fewer than 3 orders in 10 years to check it)"
    if s.startswith("MFGLT"):
        return "MAX's build time"
    return s


SKU_MAP_KEY = "pipeline_sku_map"
PRICE_REVIEWED_KEY = "price_alerts_reviewed"
REVIEW_LISTS = {"sourcing": "sourcing_reviewed", "eol": "eol_reviewed"}
CLEARED_KEY = "overbuy_cleared"
NOTES_KEY = "part_notes"
REPLACE_KEY = "part_replacements"
STATUS_KEY = "buy_status"
LOG_KEY = "buy_log"
BUYERS_KEY = "buyer_names"
# Ron's ECN app, the source of truth for ECNs; /ecn/?pn=<part> opens the
# part's ECN history there.
ECN_APP_URL = os.environ.get("ECN_APP_URL", "/ecn/")
CELEBRATE_AT = 10  # overbuys one person clears in a day earns a celebration


def _pick(item, key, label=None):
    """(label, value) for a chart point: a trend item is (day, numbers); a
    row dict takes its label from `label`."""
    if isinstance(item, dict):
        return (item.get(label), item.get(key))
    day, row = item
    return (_nice_date(day), (row or {}).get(key))


def create_app():
    app = Flask(__name__)
    app.jinja_env.filters["money"] = _money
    app.jinja_env.filters["money2"] = _money2
    app.jinja_env.filters["qty"] = _qty
    app.jinja_env.filters["nice_date"] = _nice_date
    app.jinja_env.filters["month_name"] = _month_name
    app.jinja_env.filters["lead_words"] = _lead_words
    app.jinja_env.filters["wdays"] = _wdays
    app.jinja_env.filters["pick"] = _pick
    app.jinja_env.filters["person"] = _first_name

    def part_notes():
        """{part: [note]} from PK_Ops, read once per request; {} if unreadable."""
        if "part_notes" not in g:
            from ..db import store

            try:
                g.part_notes, g.notes_error = store.get_setting(ops_engine(), NOTES_KEY, {}), None
            except Exception as exc:  # noqa: BLE001 -- pages work without notes
                g.part_notes, g.notes_error = {}, str(exc)[:200]
        return g.part_notes

    def buy_status():
        """(status, buyer names) from PK_Ops, once per request."""
        if "buy_status" not in g:
            from ..core.buy_status import DEFAULT_BUYERS
            from ..db import store

            try:
                engine = ops_engine()
                g.buy_status = store.get_setting(engine, STATUS_KEY, {})
                g.buyer_names = store.get_setting(engine, BUYERS_KEY, list(DEFAULT_BUYERS))
            except Exception:  # noqa: BLE001 -- cards still render
                g.buy_status, g.buyer_names = {}, list(DEFAULT_BUYERS)
        return g.buy_status, g.buyer_names

    def latest_once():
        """The latest plan, read once per request, for per-part helpers on
        list pages (a 2 MB read per row made All buys take 90 s)."""
        if "latest_once" not in g:
            g.latest_once = snapshot.load_latest() or {}
        return g.latest_once

    def buy_view(part):
        from ..core.buy_status import card_state

        snap = latest_once()
        status, _ = buy_status()
        recent = (snap.get("recent_po_parts") or {}).get(part, [])
        return card_state(status.get(part), snap.get("generated_at", ""), recent)

    def replacements():
        """{old: {part, use_up, why, by, at}} from PK_Ops, once per request."""
        if "replacements" not in g:
            from ..db import store

            try:
                g.replacements = store.get_setting(ops_engine(), REPLACE_KEY, {})
            except Exception:  # noqa: BLE001 -- pages work without them
                g.replacements = {}
        return g.replacements

    def held():
        """{part: hold note} -- parts someone put on hold; they come off every
        buy list until the note is removed."""
        return {
            p: next(n for n in ns if n["tag"] == "hold")
            for p, ns in part_notes().items()
            if any(n["tag"] == "hold" for n in ns)
        }

    def without_held(snap):
        """The snapshot as buyers should see it: held parts off the buy lists,
        the needs-source list and the shelf carts; and the buy list re-ranked
        by today's critical notes (a note added after the hourly plan counts
        at once, like a hold)."""
        from ..core.rank import sort_key

        crit = {p for p, ns in part_notes().items() if any(n["tag"] == "critical" for n in ns)}
        if any(bool(b.get("critical")) != (b["part"] in crit) for b in snap["buys"]):
            snap = {**snap, "buys": sorted(
                ({**b, "critical": b["part"] in crit} for b in snap["buys"]), key=sort_key)}
        hold = held()
        if not hold:
            return {**snap, "buys": [{**b, "rank": i} for i, b in enumerate(snap["buys"], 1)]}, []
        carts = []
        for c in snap.get("shelf_orders") or []:
            items = [it for it in c["items"] if it["part"] not in hold]
            if items:
                carts.append({**c, "items": items, "lines": len(items),
                              "spend": round(sum(it.get("spend", 0) for it in items), 2)})
        out = {
            **snap,
            # renumbered, so Today's top ten reads 1-10 with no gaps
            "buys": [
                {**b, "rank": i}
                for i, b in enumerate((b for b in snap["buys"] if b["part"] not in hold), 1)
            ],
            "needs_source": [b for b in snap.get("needs_source", []) if b["part"] not in hold],
            "shelf_orders": carts,
            "vendor_plan": {
                v: [ln for ln in lines if ln["part"] not in hold]
                for v, lines in (snap.get("vendor_plan") or {}).items()
            },
        }
        if snap.get("buy_mode") == "everything":  # the full-list totals, less held parts
            rows = out["buys"] + out["needs_source"]
            out["headline"] = {
                **snap["headline"],
                "all_parts": len(rows) + sum(c["lines"] for c in carts),
                "all_spend": round(sum(r.get("spend") or 0 for r in rows + carts), 2),
                "all_no_cost": sum(1 for r in rows if not r.get("unit_cost")),
            }
        on_hold = [
            {**b, "hold": hold[b["part"]]}
            for b in snap["buys"] + snap.get("needs_source", [])
            if b["part"] in hold
        ]
        return out, on_hold

    @app.context_processor
    def _ctx():
        from ..core.notes import TAG_SHORT, TAG_WORDS, TAGS

        return {
            "script_root": request.script_root,
            "version": "0.1.0",
            "notes_for": lambda part: part_notes().get(part, []),
            "note_tags": TAGS,
            "note_words": TAG_WORDS,
            "note_short": TAG_SHORT,
            "can_note": lambda: signed_in() and not g.get("notes_error"),
            "here": request.script_root + request.full_path.rstrip("?"),
            "ecn_for": ecn_for,
            "replacement_for": lambda part: replacements().get(part),
            "buy_view": buy_view,
            "buyer_names": lambda: buy_status()[1],
            "can_replace": lambda: can_edit() and not g.get("notes_error"),
            "ecn_link": lambda part: f"{ECN_APP_URL}?pn={quote(part)}",
            "ecn_app": ECN_APP_URL,
        }

    def ecn_for(part):
        """{"open": [...], "obsolete": ecn|None} from the latest plan, or None."""
        if "ecn_parts" not in g:
            snap = latest_once()
            g.ecn_parts = (snap.get("ecn") or {}).get("parts") or {}
        return g.ecn_parts.get(part)

    @app.before_request
    def _dev_lock():
        """On the test copy (.70), DEV_ALLOWED_EMAILS keeps everyone but the
        named people on production (PROD_URL)."""
        allowed = os.environ.get("DEV_ALLOWED_EMAILS", "").strip()
        if not allowed or request.endpoint in ("health", "static"):
            return None
        me = (request.headers.get("X-Auth-Request-Email") or "").strip().lower()
        if me in {e.strip().lower() for e in allowed.split(",") if e.strip()}:
            return None
        prod = os.environ.get("PROD_URL", "").rstrip("/")
        link = f'<p><a href="{prod}/">Open PK-MRP</a></p>' if prod else ""
        return (f"<!doctype html><title>PK-MRP test copy</title><body style='font-family:sans-serif;"
                f"padding:40px'><h1>This is the PK-MRP test copy.</h1><p>Use the live one instead.</p>"
                f"{link}</body>"), 403

    @app.get("/health")
    def health():
        return {"ok": True, "snapshot": bool(snapshot.load_latest())}

    @app.get("/")
    def home():
        from ..core import weekly

        snap = snapshot.load_latest()
        now = datetime.now()
        today = date.today()
        if snap is None:
            return render_template("empty.html", now=now), 200
        prev = snapshot.load_previous(snap["today"])
        snap, on_hold = without_held(snap)
        buys = snap["buys"]
        for b in buys:
            b["when"], b["tone"] = _buy_when(b, today)
        email = request.headers.get("X-Auth-Request-Email", "")
        name = _first_name(email)
        h = snap["headline"]
        progress = snapshot.progress(snap, prev)
        facts = {
            "orders": h["orders_waiting"],
            "buys": h["buy_now"],
            "cleared": (progress or {}).get("cleared"),
            "top_part": buys[0]["part"] if buys else None,
            "top_value": _money(buys[0]["order_value"])
            if buys and buys[0]["order_value"]
            else None,
        }
        return render_template(
            "home.html",
            snap=snap,
            top=buys[:10],
            more=max(len(buys) - 10, 0),
            h=h,
            progress=progress,
            name=name,
            voice=voice.speak(now, name, facts),
            now=now,
            vendor_n=vendor_n(snap),
            on_hold=on_hold,
            src_now=weekly.source_now(snap.get("needs_source") or [], today),
        )

    @app.get("/buys")
    def buys_page():
        snap, on_hold = without_held(snapshot.load_latest() or abort(404))
        today = date.today()
        who = request.args.get("who", "")
        status, _ = buy_status()

        def owner(part):
            return (status.get(part) or {}).get("owner", "")

        rows = [
            b for b in snap["buys"]
            if not who or (who == "-" and not owner(b["part"])) or owner(b["part"]) == who
        ]
        for b in rows:
            b["when"], b["tone"] = _buy_when(b, today)
        return render_template(
            "buys.html",
            snap=snap,
            rows=rows,
            who=who,
            vendor_n=vendor_n(snap),
            on_hold=on_hold,
        )

    @app.get("/buys.csv")
    def buys_csv():
        """Everything to buy, one row a part: the ranked list, parts with no
        vendor yet, and the shelf carts."""
        import csv
        import io

        snap, _ = without_held(snapshot.load_latest() or abort(404))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["list", "rank", "part", "description", "vendor", "qty", "for_booked_orders",
                    "for_safety_stock", "unit_cost", "spend", "order_by", "need_by", "days_late",
                    "lead_working_days", "orders", "sales_orders", "buyer"])
        for name, rows in (("ranked", snap["buys"]), ("no vendor", snap.get("needs_source") or [])):
            for b in rows:
                ss = min(b.get("ss_qty") or 0, b["qty"])
                w.writerow([name, b["rank"] if name == "ranked" else "", b["part"],
                            b["description"], b["vendor"], b["qty"], round(b["qty"] - ss, 3), ss,
                            b["unit_cost"] or "", b["spend"] or "", b["place_by"], b["need_by"],
                            b["days_late"], b["lead_days"], b["orders"],
                            " ".join(b["sales_orders"]), b["buyer"]])
        for cart in snap.get("shelf_orders") or []:
            for it in cart["items"]:
                w.writerow(["shelf", "", it["part"], it["description"], cart["vendor"], it["qty"],
                            "", "", round(it["spend"] / it["qty"], 4) if it["spend"] else "",
                            it["spend"] or "", "", it["need_by"], "", "", "", "", ""])
        return buf.getvalue(), 200, {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="pk-mrp-buys-{snap["today"]}.csv"',
        }

    @app.get("/overbuys")
    def overbuys_page():
        snap = snapshot.load_latest() or abort(404)
        ob = snap.get("overbuys") or {
            "po": [],
            "stock": [],
            "by_buyer": [],
            "totals": {},
            "new_days": 30,
        }
        from ..core.overbuy import REASONS, apply_cleared, clear_key
        from ..db import store

        try:
            cleared, error = store.get_setting(ops_engine(), CLEARED_KEY, {}), None
        except Exception as exc:  # noqa: BLE001 -- page still shows the overbuys
            cleared, error = {}, str(exc)[:200]
        ob = apply_cleared(ob, cleared)
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        today = date.today().isoformat()
        mine_today = sum(
            1 for c in cleared.values() if c.get("by") == who and c.get("at", "")[:10] == today
        )
        only_new = request.args.get("new") == "1"
        rows = [r for r in ob.get("po", []) if r["new"] or not only_new]
        return render_template(
            "overbuys.html",
            snap=snap,
            ob=ob,
            rows=rows,
            only_new=only_new,
            reasons=REASONS,
            reason_words={k: dict(v) for k, v in REASONS.items()},
            key_of=clear_key,
            clearable=signed_in() and error is None,
            error=error,
            saved=request.args.get("saved"),
            mine_today=mine_today,
            celebrate_at=CELEBRATE_AT,
        )

    @app.post("/overbuys/clear")
    def overbuys_clear():
        from ..core.overbuy import REASONS, clear_key
        from ..db import store

        if not signed_in():
            abort(403)
        key = request.form.get("key") or ""
        action = request.form.get("action")
        if action not in ("clear", "undo") or not key:
            abort(400)
        engine = ops_engine()
        current = store.get_setting(engine, CLEARED_KEY, {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        if action == "undo":
            current.pop(key, None)
        else:
            snap = snapshot.load_latest() or abort(404)
            ob = snap.get("overbuys") or {}
            row = next(
                (r for r in (ob.get("po") or []) + (ob.get("stock") or []) if clear_key(r) == key),
                None,
            )
            if row is None:
                abort(400, "That overbuy isn't on the current plan.")
            kind = "po" if "ref" in row else "stock"
            reason = request.form.get("reason") or ""
            note = (request.form.get("note") or "").strip()[:300]
            if reason not in dict(REASONS[kind]):
                abort(400, "Pick a reason.")
            if reason == "other" and not note:
                abort(400, "Say why in the note when the reason is Other.")
            current[key] = {
                "reason": reason,
                "note": note,
                "qty": row["qty"] if kind == "po" else row["extra"],
                "value": row["value"],
                "by": who,
                "at": datetime.now().isoformat(timespec="minutes"),
            }
        store.put_setting(engine, CLEARED_KEY, current, who)
        args = {"saved": action}
        if request.form.get("new") == "1":
            args["new"] = "1"
        return redirect(url_for("overbuys_page", **args) + "#saved")

    def alert_key(a):
        return f"{a['kind']}|{a['vendor_id']}|{a.get('part') or ''}|{a.get('po') or ''}"

    @app.get("/vendor-prices")
    def vendor_prices_page():
        from ..db import store

        vp = snapshot.load_vendor_prices() or abort(404)
        v = request.args.get("v", "").strip()
        part = request.args.get("part", "").strip()
        try:
            reviewed, error = store.get_setting(ops_engine(), PRICE_REVIEWED_KEY, {}), None
        except Exception as exc:  # noqa: BLE001 -- page still shows the prices
            reviewed, error = {}, str(exc)[:200]
        alerts = [a for a in vp["alerts"] if (not v or a["vendor_id"] == v)
                  and (not part or a.get("part") == part)]
        open_alerts = [a for a in alerts if alert_key(a) not in reviewed]
        done_alerts = [dict(a, review=reviewed[alert_key(a)]) for a in alerts
                       if alert_key(a) in reviewed]
        vendor = next((x for x in vp["vendors"] if x["vendor_id"] == v), None) if v else None
        parts = vp["parts"].get(v, []) if v else []
        prow = next((x for x in parts if x["part"] == part), None) if part else None
        lines = vp["detail"].get(f"{v}|{part}", []) if part else []
        other_vendors = []
        if part:
            for vid, rows in vp["parts"].items():
                if vid == v:
                    continue
                for r in rows:
                    if r["part"] == part:
                        name = next((x["vendor"] for x in vp["vendors"] if x["vendor_id"] == vid), vid)
                        other_vendors.append(dict(r, vendor_id=vid, vendor=name))
        snap = snapshot.load_latest()
        return render_template(
            "vendor_prices.html",
            snap=snap,
            vp=vp,
            v=v,
            part=part,
            vendor=vendor,
            parts=parts,
            prow=prow,
            lines=lines,
            other_vendors=other_vendors,
            alerts=open_alerts,
            done_alerts=done_alerts,
            key_of=alert_key,
            reviewable=signed_in() and error is None,
            error=error,
            saved=request.args.get("saved"),
        )

    @app.post("/vendor-prices/review")
    def vendor_prices_review():
        from ..db import store

        if not signed_in():
            abort(403)
        key = request.form.get("key") or ""
        action = request.form.get("action")
        if action not in ("review", "undo") or not key:
            abort(400)
        engine = ops_engine()
        current = store.get_setting(engine, PRICE_REVIEWED_KEY, {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        if action == "undo":
            current.pop(key, None)
        else:
            vp = snapshot.load_vendor_prices() or abort(404)
            a = next((x for x in vp["alerts"] if alert_key(x) == key), None)
            if a is None:
                abort(400, "That item isn't on the current list.")
            current[key] = {
                "note": (request.form.get("note") or "").strip()[:300],
                "impact": a["impact"],
                "by": who,
                "at": datetime.now().isoformat(timespec="minutes"),
            }
        store.put_setting(engine, PRICE_REVIEWED_KEY, current, who)
        back = request.form.get("back") or ""
        if not back.startswith("/") or back.startswith("//") or "\\" in back:
            back = url_for("vendor_prices_page")
        sep = "&" if "?" in back else "?"
        return redirect(f"{back.split('#')[0]}{sep}saved={action}#look")

    def idea_key(s):
        return f"{s['kind']}|{s.get('vendor_id') or ''}|{s.get('part') or ''}|{s.get('to_vendor_id') or s.get('to_vendor') or ''}"

    def reviewed_list(name):
        from ..db import store

        try:
            return store.get_setting(ops_engine(), REVIEW_LISTS[name], {}), None
        except Exception as exc:  # noqa: BLE001 -- page still shows
            return {}, str(exc)[:200]

    @app.get("/sourcing")
    def sourcing_page():
        data = snapshot.load_json("sourcing.json") or abort(404)
        catalog = snapshot.load_json("distributor_ideas.json") or []
        kind = request.args.get("kind", "")
        reviewed, error = reviewed_list("sourcing")
        # ideas ready to act on first; big gaps that need a scope check after them
        ideas = sorted(data["ideas"] + catalog,
                       key=lambda s: (bool(s.get("check_scope")), -s["saving"], -s.get("hours_year", 0)))
        shown = [s for s in ideas if (not kind or s["kind"] == kind)]
        open_ = [s for s in shown if idea_key(s) not in reviewed]
        done = [dict(s, review=reviewed[idea_key(s)]) for s in shown if idea_key(s) in reviewed]
        counts = {}
        for s in ideas:
            if idea_key(s) not in reviewed:
                counts[s["kind"]] = counts.get(s["kind"], 0) + 1
        snap = snapshot.load_latest()
        return render_template(
            "sourcing.html", snap=snap, data=data, ideas=open_, done=done, kind=kind,
            counts=counts,
            savings=sum(s["saving"] for s in ideas
                        if idea_key(s) not in reviewed and not s.get("check_scope")),
            scope_n=sum(1 for s in ideas if s.get("check_scope") and idea_key(s) not in reviewed),
            research=(snap or {}).get("research") or {}, key_of=idea_key,
            reviewable=signed_in() and error is None, error=error, saved=request.args.get("saved"),
        )

    @app.get("/sourcing/standards.csv")
    def sourcing_standards_csv():
        import csv
        import io

        data = snapshot.load_json("sourcing.json") or abort(404)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["part", "description", "standard", "last_paid", "last_po", "gap_pct",
                    "qty_12m", "ppv_12m"])
        for s in data.get("standards", []):
            e = s["evidence"]
            w.writerow([s["part"], s["description"], e["std"], e["last_price"], e["last_po"],
                        e["gap_pct"], e["ttm_qty"], s["ppv_year"]])
        return buf.getvalue(), 200, {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="standard-cost-fixes-{date.today()}.csv"',
        }

    def eol_key(i):
        sig = i["signals"][0] if i.get("signals") else {}
        return f"{i['part']}|{i['kind']}|{sig.get('source', '')}|{i.get('last_order') or ''}"

    @app.get("/eol")
    def eol_page():
        data = snapshot.load_json("eol.json") or {"items": [], "counts": {}}
        reviewed, error = reviewed_list("eol")
        items = [i for i in data["items"] if eol_key(i) not in reviewed]
        done = [dict(i, review=reviewed[eol_key(i)]) for i in data["items"] if eol_key(i) in reviewed]
        snap = snapshot.load_latest()
        return render_template(
            "eol.html", snap=snap, items=items, done=done, research=(snap or {}).get("research") or {},
            key_of=eol_key, reviewable=signed_in() and error is None, error=error,
            saved=request.args.get("saved"),
        )

    @app.post("/review/<name>")
    def review_save(name):
        from ..db import store

        if name not in REVIEW_LISTS or not signed_in():
            abort(403)
        key = request.form.get("key") or ""
        action = request.form.get("action")
        if action not in ("review", "undo") or not key:
            abort(400)
        engine = ops_engine()
        current = store.get_setting(engine, REVIEW_LISTS[name], {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        if action == "undo":
            current.pop(key, None)
        else:
            current[key] = {
                "note": (request.form.get("note") or "").strip()[:300],
                "by": who,
                "at": datetime.now().isoformat(timespec="minutes"),
            }
        store.put_setting(engine, REVIEW_LISTS[name], current, who)
        back = request.form.get("back") or ""
        if not back.startswith("/") or back.startswith("//") or "\\" in back:
            back = url_for("sourcing_page" if name == "sourcing" else "eol_page")
        sep = "&" if "?" in back else "?"
        return redirect(f"{back.split('#')[0]}{sep}saved={action}#list")

    @app.get("/training")
    def training_page():
        snap = snapshot.load_latest()
        example = (snap or {}).get("buys", [None])[0] if snap and snap.get("buys") else None
        if example:
            example["when"], example["tone"] = _when(example["place_by"], date.today())
        return render_template("training.html", snap=snap, example=example, whats_new=WHATS_NEW)

    @app.get("/committed")
    def committed_page():
        snap = snapshot.load_latest() or abort(404)
        plans = {cp["part"]: cp for cp in snap.get("committed_plans", [])}
        rows = snap.get("segments", [])
        vendors = sorted({cp["vendor"] for cp in plans.values() if cp["vendor"]})
        return render_template(
            "committed.html",
            snap=snap,
            rows=rows,
            plans=plans,
            vendors=vendors,
            counts=snap.get("segment_counts", {}),
        )

    @app.get("/committed/plan/<path:part>")
    def committed_plan(part):
        snap = snapshot.load_latest() or abort(404)
        cp = next((c for c in snap.get("committed_plans", []) if c["part"] == part), None)
        return render_template("_committed_plan.html", cp=cp or abort(404))

    @app.get("/committed/forecast.csv")
    def forecast_csv():
        """The supplier forecast letter: 12 months, frozen / firm / indicative."""
        import csv
        import io

        from flask import Response

        snap = snapshot.load_latest() or abort(404)
        vendor = request.args.get("vendor", "")
        plans = [c for c in snap.get("committed_plans", []) if not vendor or c["vendor"] == vendor]
        if not plans:
            abort(404)
        months = [m["month"][:7] for m in plans[0]["schedule"]]
        tags = [m["horizon"] for m in plans[0]["schedule"]]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            [
                "PK forecast",
                snap["today"],
                "frozen = months 1-3, firm = 4-6, "
                "indicative = 7-12. Quantities are PK's requirement by month.",
            ]
        )
        w.writerow(["vendor", "our part", "your part", "description", *months])
        w.writerow(["", "", "", "", *tags])
        for c in sorted(plans, key=lambda c: (c["vendor"], c["part"])):
            w.writerow(
                [
                    c["vendor"],
                    c["part"],
                    c["vendor_part"],
                    c["description"],
                    *[_qty(m["requirement"]) for m in c["schedule"]],
                ]
            )
        name = (vendor or "all-vendors").replace(" ", "-").replace("/", "-")[:40]
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=pk-forecast-{name}-{snap['today']}.csv"
                )
            },
        )

    @app.get("/lead-times")
    def params_page():
        snap = snapshot.load_latest() or abort(404)
        rows = snap.get("params", [])
        direction = request.args.get("direction", "")
        if direction in ("longer", "shorter"):
            rows = [r for r in rows if r["direction"] == direction]
        return render_template(
            "params.html",
            snap=snap,
            rows=rows,
            direction=direction,
            all_rows=snap.get("params", []),
        )

    @app.get("/lead-times.csv")
    def params_csv():
        import csv
        import io

        from flask import Response

        from ..core.params import CSV_COLUMNS

        snap = snapshot.load_latest() or abort(404)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(snap.get("params", []))
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": f"attachment; filename=pk-mrp-lead-times-{snap['today']}.csv"
            },
        )

    @app.get("/api/parts")
    def api_parts():
        """Part search for pickers: number fragments or description words."""
        from ..core.search import find

        data = snapshot.load_atp()
        q = (request.args.get("q") or "").strip()
        if not data or len(q) < 2:
            return {"parts": []}
        lines = data["timelines"]
        catalogue = (
            (p, v[1], v[0], p in lines and (lines[p][0] > 0 or bool(lines[p][1])))
            for p, v in data["parts"].items()
        )
        out = []
        for p, desc, ptype, active in find(q, catalogue, limit=12):
            out.append(
                {
                    "part": p,
                    "description": desc,
                    "type": "make" if ptype == "A" else "buy",
                    "on_hand": lines.get(p, [0])[0],
                    "active": active,
                }
            )
        return {"parts": out}

    @app.get("/part")
    def part_page():
        """One part: what PK-MRP says to buy next to what MAX MRP says, and
        where their demand differs."""
        from ..core import part_view
        from ..core.search import find

        data = snapshot.load_part_plans()
        part = (request.args.get("part") or "").strip().upper()
        horizon = request.args.get("h") or "6"
        if horizon not in part_view.HORIZONS:
            horizon = "6"
        view, entry, error = None, None, None
        if part and data:
            plans = data["parts"]
            if part not in plans:
                hits = find(
                    part,
                    ((p, e["info"]["description"], e["info"]["type"], bool(e["pk"] or e["max_dem"]))
                     for p, e in plans.items()),
                    1,
                )
                if hits:
                    part = hits[0][0]
            if part in plans:
                entry = plans[part]
                view = part_view.compare(entry, date.fromisoformat(data["today"]), horizon)
            else:
                error = (
                    f"Nothing planned for “{part}” on either side — no stock, open orders "
                    "or demand in PK-MRP or MAX. Try part of the number or a word from the description."
                )
        snap = snapshot.load_latest() or {}
        on_list = next((b for b in snap.get("buys", []) if b["part"] == part), None)
        return render_template(
            "part.html",
            data=data,
            part=part,
            horizon=horizon,
            horizons=list(part_view.HORIZONS),
            entry=entry,
            view=view,
            on_list=on_list,
            error=error,
            snap=snap,
        )

    @app.get("/promise")
    def promise_page():
        from ..core import atp
        from ..core.netting import Part

        data = snapshot.load_atp()
        part = (request.args.get("part") or "").strip().upper()
        result, error = None, None
        try:
            qty = float(request.args.get("qty") or 1)
        except ValueError:
            qty, error = 1.0, "Quantity has to be a number."
        asked = request.args.get("date") or ""
        if part and data and not error and part not in data["parts"]:
            from ..core.search import find

            hits = find(part, ((p, v[1], v[0], False) for p, v in data["parts"].items()), 1)
            if hits:
                part = hits[0][0]
        if part and data and not error:
            if part not in data["parts"]:
                error = (
                    f"Nothing matches “{part}” — try part of the number "
                    "or a word from the description."
                )
            else:
                today = date.fromisoformat(data["today"])
                parts = {
                    p: Part(p, t, description=desc, mfg_lt=mfg, purchase_lt=pur)
                    for p, (t, desc, mfg, pur, *_) in data["parts"].items()
                }
                lines = {
                    p: (start, [(date.fromisoformat(d) if d else None, q) for d, q in ev])
                    for p, (start, ev) in data["timelines"].items()
                }
                children = {p: [tuple(k) for k in kids] for p, kids in data["children"].items()}
                lead = data["lead"]

                def lead_of(p):
                    return lead.get(p) or (parts[p].purchase_lt if p in parts else 0)

                requested = date.fromisoformat(asked) if asked else None
                result = atp.promise(part, qty, requested, children, lines, parts, lead_of, today)
                result["description"] = parts[part].description
                result["binding_description"] = (
                    parts[result["binding"]].description if result["binding"] in parts else ""
                )
        return render_template(
            "promise.html",
            data=data,
            part=part,
            qty=qty,
            asked=asked,
            result=result,
            error=error,
            snap=snapshot.load_latest(),
        )

    @app.get("/why/<path:part>")
    def why(part):
        """The why trace for one buy -- an HTMX fragment."""
        snap = snapshot.load_latest() or abort(404)
        rows = snap["buys"] + snap.get("needs_source", [])
        b = next((b for b in rows if b["part"] == part), None) or abort(404)
        crit = any(n["tag"] == "critical" for n in part_notes().get(part, []))
        b = {**b, "critical": crit}  # today's note, as the list ranks it
        return render_template("_why.html", b=b, today_iso=date.today().isoformat())

    def vendor_counts(snap, today, soon):
        """[(vendor, lines due now or late, lines in 4 weeks, $ in 4 weeks)]."""
        from ..core.calendar import plus_workdays
        from ..core.vendor_order import window

        # everything still to buy when buying everything now, else 4 weeks
        four = date.max if snap.get("buy_mode") == "everything" else plus_workdays(today, 20)
        out = []
        for v, lines in (snap.get("vendor_plan") or {}).items():
            rows = window(lines, today, four, soon)
            due = sum(1 for r in rows if r["status"] != "upcoming")
            out.append((v, due, len(rows), round(sum(r["spend"] for r in rows), 2)))
        return out

    def vendor_n(snap):
        """{vendor: parts to order from them in 4 weeks} for "+n more" links."""
        from ..core.calendar import plus_workdays

        today = date.fromisoformat(snap["today"])
        return {v: n for v, _due, n, _s in vendor_counts(snap, today, plus_workdays(today, 5))}

    def ledger_impact(today, so_values):
        """(impact dict, error text) from the Decision Ledger in PK_Ops."""
        from sqlalchemy import select

        from ..core.analytics import impact
        from ..db import store

        try:
            engine = ops_engine()
            r, o = store.recommendation, store.outcome
            with engine.connect() as conn:
                recs = [
                    dict(x._mapping)
                    for x in conn.execute(
                        select(
                            r.c.rec_id,
                            r.c.kind,
                            r.c.part,
                            r.c.ref,
                            r.c.qty,
                            r.c.place_by,
                            r.c.created_at,
                            r.c.closed_at,
                            r.c.why_json,
                        )
                    )
                ]
                outs = [
                    dict(x._mapping)
                    for x in conn.execute(select(o.c.rec_id, o.c.what, o.c.event_date, o.c.qty))
                ]
        except Exception as exc:  # noqa: BLE001 -- the rest of the page stands
            return None, str(exc)[:200]
        for x in recs:
            try:
                why = json.loads(x.pop("why_json") or "{}")
            except ValueError:
                why = {}
            x["sales_orders"] = why.get("sales_orders") or []
            x["order_values"] = why.get("order_values") or {}
        atp = snapshot.load_atp() or {}
        cost = {p: v[4] for p, v in (atp.get("parts") or {}).items() if len(v) > 4 and v[4]}
        return impact(recs, outs, cost, today, so_values), None

    @app.get("/analytics")
    def analytics_page():
        snap = snapshot.load_latest() or abort(404)
        today = date.fromisoformat(snap["today"])
        an = snap.get("analytics") or {}
        trend = sorted(snapshot.load_trend().items())
        imp, imp_error = ledger_impact(today, snap.get("so_values") or {})
        names = (snapshot.load_atp() or {}).get("parts") or {}
        bd = an.get("breakdown") or {}
        for r in bd.get("products") or []:
            desc = (names.get(r["name"]) or [None, ""])[1]
            if desc:
                r["name"] = f"{r['name']} · {desc.title()[:26]}"
        return render_template(
            "analytics.html",
            snap=snap,
            vd=an.get("vendor_delivery") or {},
            bd=bd,
            trend=trend,
            imp=imp,
            imp_error=imp_error,
            ob=(snap.get("overbuys") or {}).get("totals") or {},
            h=snap["headline"],
        )

    def weekly_html(base_url):
        """The Monday digest, rendered with live data (also /weekly)."""
        from ..cli import WEEKLY_KEY
        from ..core import weekly
        from ..core.overbuy import apply_cleared, clear_key
        from ..db import store

        # held parts are off the buy lists here too (same view as Today)
        snap, _ = without_held(snapshot.load_latest() or abort(404))
        today = date.fromisoformat(snap["today"])
        # the same filters as each page: cleared overbuys, reviewed alerts
        try:
            engine = ops_engine()
            log = store.get_setting(engine, LOG_KEY, [])
            cleared = store.get_setting(engine, CLEARED_KEY, {})
            price_rev = store.get_setting(engine, PRICE_REVIEWED_KEY, {})
            eol_rev = store.get_setting(engine, REVIEW_LISTS["eol"], {})
            seen = (store.get_setting(engine, WEEKLY_KEY, {}) or {}).get("seen")
        except Exception:  # noqa: BLE001 -- send without those filters
            log, cleared, price_rev, eol_rev, seen = [], {}, {}, {}, None
        eol_items = [i for i in (snapshot.load_json("eol.json") or {}).get("items", [])
                     if eol_key(i) not in eol_rev]
        alerts = [a for a in (snapshot.load_vendor_prices() or {}).get("alerts", [])
                  if alert_key(a) not in price_rev]
        ob = apply_cleared(snap.get("overbuys") or {}, cleared)
        sections = weekly.priorities(
            snap, today, eol_items, alerts, ob.get("po") or [], weekly.done_week(log, today),
            seen, price_key=alert_key, overbuy_key=clear_key)
        imp, _ = ledger_impact(today, snap.get("so_values") or {})
        wk = weekly.build(snap, snapshot.load_trend(), log, imp, today, sections)
        return render_template("email_weekly.html", wk=wk, base_url=base_url.rstrip("/")), wk

    app.config["WEEKLY_HTML"] = weekly_html

    @app.get("/weekly/email")
    def weekly_email():
        if not signed_in():
            abort(403)
        html, _ = weekly_html(request.url_root.rstrip("/") + request.script_root)
        return html

    @app.get("/weekly")
    def weekly_page():
        from ..cli import DEFAULT_RECIPIENTS, RECIPIENTS_KEY, WEEKLY_KEY
        from ..db import store

        if not signed_in():
            abort(403)
        try:
            engine = ops_engine()
            to = store.get_setting(engine, RECIPIENTS_KEY, DEFAULT_RECIPIENTS)
            last = store.get_setting(engine, WEEKLY_KEY, {})
        except Exception:  # noqa: BLE001
            to, last = DEFAULT_RECIPIENTS, {}
        return render_template(
            "weekly.html", snap=snapshot.load_latest(), to=to, last=last,
            editable=can_edit(), scheduler=os.environ.get("SCHEDULER_ENABLED", "0") == "1",
            me=request.headers.get("X-Auth-Request-Email", ""),
            sent=request.args.get("sent"), error=request.args.get("error"),
        )

    @app.post("/weekly/recipients")
    def weekly_recipients():
        from ..cli import RECIPIENTS_KEY
        from ..db import store

        if not can_edit():
            abort(403)
        emails = sorted({
            e.strip().lower() for e in re.split(r"[\s,;]+", request.form.get("emails", ""))
            if e.strip()
        })
        bad = [e for e in emails if not e.endswith(("@pkinetics.com", "@photonkinetics.com"))]
        if bad:
            abort(400, f"Only PK addresses: {', '.join(bad)}")
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        store.put_setting(ops_engine(), RECIPIENTS_KEY, emails, who)
        return redirect(url_for("weekly_page"))

    @app.post("/weekly/test")
    def weekly_test():
        from ..cli import send_weekly

        if not signed_in():
            abort(403)
        me = request.headers.get("X-Auth-Request-Email", "")
        if "@" not in me:
            abort(400, "Can't tell who you are to send you a test.")
        sent, err = send_weekly([me], record=False)
        return redirect(url_for("weekly_page", sent=",".join(sent), error=err or None))

    @app.get("/vendors")
    def vendors_page():
        from ..core.calendar import plus_workdays

        snap, _ = without_held(snapshot.load_latest() or abort(404))
        today = date.fromisoformat(snap["today"])
        rows = vendor_counts(snap, today, plus_workdays(today, 5))
        rows = [r for r in rows if r[2]]
        rows.sort(key=lambda r: (-r[1], -r[3], r[0]))
        return render_template("vendors.html", snap=snap, rows=rows)

    @app.get("/vendor")
    def vendor_page():
        from ..core.calendar import plus_workdays
        from ..core.vendor_order import window

        snap, _ = without_held(snapshot.load_latest() or abort(404))
        name = request.args.get("v", "")
        plan = snap.get("vendor_plan") or {}
        if name not in plan:
            abort(404)
        everything = snap.get("buy_mode") == "everything"
        default = "all" if everything else "4"
        weeks = request.args.get("weeks", default)
        if weeks not in ("1", "2", "4", "8", "12") + (("all",) if everything else ()):
            weeks = default
        weeks = weeks if weeks == "all" else int(weeks)
        today = date.fromisoformat(snap["today"])
        soon = plus_workdays(today, 5)
        until = date.max if weeks == "all" else plus_workdays(today, weeks * 5)
        lines = window(plan[name], today, until, soon)
        plans = {cp["part"]: cp for cp in snap.get("committed_plans", [])}
        for ln in lines:
            cp = plans.get(ln["part"])
            ln["release"] = cp["releases"][0] if cp and cp.get("releases") else None
        furthest = date.max if everything else plus_workdays(today, 60)
        later = len(window(plan[name], today, furthest, soon)) - len(lines)
        return render_template(
            "vendor.html",
            snap=snap,
            vendor=name,
            lines=lines,
            weeks=weeks,
            later=later,
            pos=(snap.get("vendor_pos") or {}).get(name, []),
            focus=request.args.get("part", ""),
        )

    def ops_engine():
        """PK_Ops for settings; tests put a SQLite engine in OPS_ENGINE."""
        if app.config.get("OPS_ENGINE") is None:
            from ..config import DbConfig
            from ..db import store

            app.config["OPS_ENGINE"] = store.ops_engine(DbConfig.from_env())
        return app.config["OPS_ENGINE"]

    def can_edit():
        # pk_access sets pk_role; viewers read, admins and developers confirm.
        role = getattr(request, "pk_role", app.config.get("DEFAULT_ROLE"))
        return role in ("admin", "developer")

    def signed_in():
        # Anyone signed in to PK-MRP (buyers are viewers) may clear an overbuy
        # or note a part; neither changes a plan, and who did it is kept.
        return bool(getattr(request, "pk_role", app.config.get("DEFAULT_ROLE")))

    def sku_map():
        """(confirmed map, error text or None)."""
        from ..db import store

        try:
            return store.get_setting(ops_engine(), SKU_MAP_KEY, {}), None
        except Exception as exc:  # noqa: BLE001 -- page still shows proposals
            return {}, str(exc)[:200]

    @app.get("/pipeline")
    def pipeline_page():
        snap = snapshot.load_latest() or abort(404)
        pl = snap.get("pipeline") or {}
        confirmed, error = sku_map()
        proposals = pl.get("proposals") or {}
        todo = [u for u in pl.get("unmapped", []) if u["sku"] not in confirmed]
        for u in todo:
            u["proposal"] = proposals.get(u["sku"]) or {"confidence": "none", "candidates": []}
        rank = {"strong": 0, "likely": 1, "weak": 2, "none": 3}
        todo.sort(key=lambda u: (rank[u["proposal"]["confidence"]], -u["weighted_qty"]))
        done = sorted(confirmed.items(), key=lambda kv: kv[0].lower())
        return render_template(
            "pipeline.html",
            snap=snap,
            pl=pl,
            todo=todo,
            done=done,
            error=error,
            editable=can_edit() and error is None,
            saved=request.args.get("saved"),
        )

    @app.post("/pipeline/map")
    def pipeline_map():
        from ..db import store

        if not can_edit():
            abort(403)
        sku = (request.form.get("sku") or "").strip()
        action = request.form.get("action")
        if not sku or action not in ("use", "skip", "clear"):
            abort(400)
        engine = ops_engine()
        current = store.get_setting(engine, SKU_MAP_KEY, {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        stamp = {"by": who, "at": datetime.now().isoformat(timespec="minutes")}
        if action == "clear":
            current.pop(sku, None)
        elif action == "skip":
            current[sku] = {"skip": True, **stamp}
        else:
            part = (request.form.get("part") or "").strip().upper()
            atp = snapshot.load_atp()
            if not part or (atp and part not in atp["parts"]):
                abort(400, f"{part or 'No part'} isn't a make or buy part in MAX.")
            try:
                per = float(request.form.get("qty_per") or 1)
            except ValueError:
                abort(400)
            if per <= 0:
                abort(400)
            current[sku] = {"part": part, "qty_per": per, **stamp}
        store.put_setting(engine, SKU_MAP_KEY, current, who)
        return redirect(url_for("pipeline_page", saved=sku) + "#saved")

    @app.get("/notes")
    def notes_page():
        from ..core.notes import TAGS, listing

        snap = snapshot.load_latest()
        atp = snapshot.load_atp() or {}
        descriptions = {p: v[1] for p, v in (atp.get("parts") or {}).items()}
        tag = request.args.get("tag") or None
        notes = part_notes()
        moved = (snap or {}).get("replaced") or {}
        rules = sorted(
            ({"old": o, **r, "moved": moved.get(o)} for o, r in replacements().items()),
            key=lambda r: r["old"],
        )
        return render_template(
            "notes.html",
            snap=snap,
            rules=rules,
            descriptions=descriptions,
            replace=(request.args.get("replace") or "").strip().upper(),
            rows=listing(notes, descriptions, tag),
            counts={t: sum(1 for ns in notes.values() for n in ns if n["tag"] == t) for t, _ in TAGS},
            total=sum(len(ns) for ns in notes.values()),
            tag=tag,
            error=g.get("notes_error"),
            saved=request.args.get("saved"),
        )

    @app.post("/notes")
    def notes_save():
        from ..core import notes as pn
        from ..db import store

        if not signed_in():
            abort(403)
        part = (request.form.get("part") or "").strip().upper()
        action = request.form.get("action")
        back = request.form.get("next") or ""
        if not back.startswith("/") or back.startswith("//"):
            back = url_for("notes_page")
        if not part or action not in ("add", "remove"):
            abort(400)
        engine = ops_engine()
        current = store.get_setting(engine, NOTES_KEY, {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        if action == "remove":
            current = pn.remove(current, part, request.form.get("id") or "")
        else:
            atp = snapshot.load_atp()
            if atp and part not in atp["parts"]:
                abort(400, f"{part} isn't a part in MAX.")
            try:
                current = pn.add(
                    current,
                    part,
                    request.form.get("tag"),
                    request.form.get("text"),
                    who,
                    datetime.now().isoformat(timespec="minutes"),
                )
            except ValueError as exc:
                abort(400, str(exc))
        store.put_setting(engine, NOTES_KEY, current, who)
        sep = "&" if "?" in back else "?"
        return redirect(f"{back.split('#')[0]}{sep}noted={part}")

    @app.get("/check")
    def audit_page():
        snap = snapshot.load_latest() or abort(404)
        au = snap.get("audit") or {"counts": {}, "findings": [], "trend": []}
        groups = {}
        for f in au.get("findings", []):
            groups.setdefault(f["check"], []).append(f)
        return render_template("audit.html", snap=snap, au=au, groups=groups)

    @app.get("/fix-max")
    def fix_max_page():
        snap = snapshot.load_latest() or abort(404)
        fx = snap.get("fix_max") or {"status": "off"}
        return render_template("fix_max.html", snap=snap, fx=fx)

    @app.get("/safety-stock")
    def safety_page():
        data = snapshot.load_json("safety_stock.json") or {"rows": [], "counts": {}}
        rows = [r for r in data["rows"] if r["verdict"] != "trusted"]
        return render_template("safety_stock.html", snap=snapshot.load_latest(), data=data, rows=rows)

    @app.get("/safety-stock.csv")
    def safety_csv():
        import csv
        import io

        data = snapshot.load_json("safety_stock.json") or abort(404)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["part", "description", "max_safety_stock", "pk_mrp_holds", "verdict", "why",
                    "used_last_12m", "used_12m_before", "last_used", "booked", "use_per_month",
                    "months_of_use", "unit_cost", "value_not_held"])
        for r in data["rows"]:
            w.writerow([r["part"], r["description"], r["ss"], r["use"], r["verdict"], r["why"],
                        r["used_12m"], r["used_prior_12m"], r["last_used"] or "", r["booked"],
                        r["rate"], r["months"] if r["months"] is not None else "", r["unit_cost"],
                        r["value_not_held"]])
        name = f"safety-stock-{(snapshot.load_latest() or {}).get('today', date.today())}.csv"
        return buf.getvalue(), 200, {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{name}"',
        }

    @app.get("/excess")
    def excess_page():
        from ..core.excess import TIERS

        data = snapshot.load_json("excess.json") or {"rows": [], "totals": {}}
        return render_template("excess.html", snap=snapshot.load_latest(), data=data,
                               rows=data["rows"][:500], tiers=TIERS)

    @app.get("/excess.csv")
    def excess_csv():
        import csv
        import io

        from ..core.excess import TIERS

        data = snapshot.load_json("excess.json") or abort(404)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["part", "description", "made_or_bought", "measured_against", "long_lead",
                    "on_hand", "booked_demand", "needed", "extra", "unit_cost_each",
                    "extra_value", "on_hand_value", "tier", "tier_means", "used_last_12m",
                    "used_12m_before", "last_used", "months_of_use_in_extra"])
        for r in data["rows"]:
            w.writerow([r["part"], r["description"], r["kind"], r["basis"],
                        "yes" if r["long_lead"] else "", r["on_hand"], r["booked"], r["needed"],
                        r["extra"], r["unit_cost"], r["value"], r["on_hand_value"], r["tier"],
                        TIERS[r["tier"]], r["used_12m"], r["used_prior_12m"], r["last_used"] or "",
                        r["months_of_use"] if r["months_of_use"] is not None else ""])
        name = f"excess-stock-{(snapshot.load_latest() or {}).get('today', date.today())}.csv"
        return buf.getvalue(), 200, {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{name}"',
        }

    @app.get("/fix-max.csv")
    def fix_max_csv():
        import csv
        import io

        from ..core.fix_max import bulk_rows

        snap = snapshot.load_latest() or abort(404)
        fx = snap.get("fix_max") or {}
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["record", "order", "line", "delivery", "current_part", "change_to",
                    "qty", "due", "customer_or_bill", "ecn"])
        w.writerows(bulk_rows(fx))
        name = f"fix-in-max-{snap['today']}.csv"
        return buf.getvalue(), 200, {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{name}"',
        }

    @app.post("/buy-status")
    def buy_status_save():
        from ..core import buy_status as bs
        from ..db import store

        if not signed_in():
            abort(403)
        part = (request.form.get("part") or "").strip().upper()
        action = request.form.get("action")
        back = request.form.get("next") or ""
        if not back.startswith("/") or back.startswith("//"):
            back = url_for("home")
        if not part or action not in ("owner", "done", "undo"):
            abort(400)
        engine = ops_engine()
        status = store.get_setting(engine, STATUS_KEY, {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        at = datetime.now().isoformat(timespec="seconds")
        if action == "owner":
            _, names = buy_status()
            owner = request.form.get("owner") or ""
            if owner and owner not in names:
                abort(400, "Pick a name from the list.")
            store.put_setting(engine, STATUS_KEY, bs.set_owner(status, part, owner, who, at), who)
        else:
            log = store.get_setting(engine, LOG_KEY, [])
            if action == "done":
                snap = snapshot.load_latest() or {}
                buy = next((b for b in snap.get("buys", []) + snap.get("needs_source", [])
                            if b["part"] == part), None)
                status, log = bs.mark_done(status, log, part, request.form.get("po"), who, at, buy)
            else:
                status, log = bs.undo_done(status, log, part, who, at)
            store.put_setting(engine, STATUS_KEY, status, who)
            store.put_setting(engine, LOG_KEY, log, who)
        return redirect(back)

    @app.get("/done")
    def done_page():
        from datetime import timedelta

        from ..db import store

        snap = snapshot.load_latest()
        try:
            log = store.get_setting(ops_engine(), LOG_KEY, [])
            error = None
        except Exception as exc:  # noqa: BLE001
            log, error = [], str(exc)[:200]
        period = request.args.get("period", "7")
        who = request.args.get("who", "")
        cutoff = None
        if period in ("1", "7", "30"):
            cutoff = (datetime.now() - timedelta(days=int(period) - 1)).date().isoformat()
        rows = [
            e for e in reversed(log)
            if (not cutoff or e["at"][:10] >= cutoff)
            and (not who or e.get("owner") == who or e["by"].split("@")[0].split(".")[0].lower() == who.lower())
        ]
        counts = {k: sum(1 for e in rows if e.get("check") == k)
                  for k in ("confirmed", "waiting", "no_po", "undone")}
        return render_template("done.html", snap=snap, rows=rows, counts=counts,
                               period=period, who=who, error=error)

    @app.post("/replacements")
    def replacements_save():
        from ..db import store

        if not can_edit():
            abort(403)
        old = (request.form.get("old") or "").strip().upper()
        action = request.form.get("action")
        if not old or action not in ("set", "remove"):
            abort(400)
        engine = ops_engine()
        current = store.get_setting(engine, REPLACE_KEY, {})
        who = request.headers.get("X-Auth-Request-Email", "") or "unknown"
        if action == "remove":
            current.pop(old, None)
        else:
            new = (request.form.get("new") or "").strip().upper()
            atp = snapshot.load_atp()
            for p in (old, new):
                if not p or (atp and p not in atp["parts"]):
                    abort(400, f"{p or 'No part'} isn't a make or buy part in MAX.")
            if new == old:
                abort(400, "A part can't replace itself.")
            current[old] = {
                "part": new,
                "use_up": request.form.get("use_up") == "1",
                "why": (request.form.get("why") or "").strip()[:300],
                "by": who,
                "at": datetime.now().isoformat(timespec="minutes"),
            }
        store.put_setting(engine, REPLACE_KEY, current, who)
        return redirect(url_for("notes_page", replaced=old) + "#replace")

    app.config["DATA_DIR"] = os.environ.get("DATA_DIR", snapshot.DATA_DIR)
    return app
