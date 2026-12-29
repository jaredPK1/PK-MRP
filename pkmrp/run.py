"""One planning run: extract from MAX, plan, return everything a page or a
report needs. The only place extract (I/O) meets core (pure)."""

import time
from datetime import date, timedelta

import pandas as pd

from .core import analytics, consign, leadtime, segment, skumap, supersede, supply, vendor_price
from .core import part_types as part_types_mod
from .core import committed as committed_mod
from .core import fix_max as fix_max_mod
from .core import load_plan
from .core import demand as demand_mod
from .core import pipeline as pipeline_mod
from .core import shelf as shelf_mod
from .core.bom import children_map
from .core.calendar import plus_workdays
from .core.netting import Part, plan
from .core.settings import PlanSettings
from .db import extract


def _sku_proposals(erp, pipeline, parts, today, timed):
    """Proposed MAX parts for each unmapped pipeline SKU; {} if it can't."""
    skus = [u["sku"] for u in pipeline["unmapped"]]
    if not skus:
        return {}
    try:
        booked = timed("booked_skus", extract.booked_skus, erp)
        lines = timed("booked_so_lines", extract.booked_so_lines, erp)
        sold = timed("last_sold", extract.last_sold, erp)
    except Exception:  # noqa: BLE001 -- the page still lists them, unproposed
        return {}
    last = {
        r.part: r.last_sold.date()
        for r in sold.itertuples(index=False)
        if r.last_sold == r.last_sold
    }
    catalogue = {p: (v.type, v.description) for p, v in parts.items()}
    return skumap.propose(skus, booked, lines, catalogue, last, today)


def build_plan(
    erp, settings=None, today=None, history_months=24, sku_map=None, replacements=None,
    no_stock=None, critical=None,
):
    """`sku_map` is the confirmed pipeline_sku_map (mrp_settings), or None;
    `replacements` the part_replacements rules (old -> new), or None;
    `no_stock` {part: why} parts not to hold MAX safety stock on;
    `critical` {part} noted critical (safety stock kept, ranked by orders)."""
    settings = settings or PlanSettings()
    today = today or date.today()
    timings = {}

    def timed(name, fn, *a):
        t = time.time()
        out = fn(*a)
        timings[name] = round(time.time() - t, 2)
        return out

    parts_df = timed("parts", extract.parts, erp)
    # S/O planned as make/buy, mistyped parts corrected (listed on Fix in MAX)
    parts_df, type_fixes = part_types_mod.normalize(parts_df, settings)
    bom_df = timed("bom", extract.bom, erp)
    so_df = timed("open_so_lines", extract.open_so_lines, erp)
    # Orders parked on 2030+ dates plan into Load Plan months with room;
    # Fix in MAX still reads the lines as MAX has them.
    so_max = so_df
    load_slots = None
    if settings.load_plan_slotting:
        so_df, load_slots = load_plan.slot(so_df, settings, today)
    vendors_df = timed("vendors", extract.vendors, erp)
    pv_df = timed("part_vendors", extract.part_vendors, erp)
    stock_df = timed("stock", extract.stock, erp)
    po_df = timed("open_pos", extract.open_pos, erp)
    wo_df = timed("open_wos", extract.open_wos, erp)
    req_df = timed("wo_requirements", extract.wo_requirements, erp)
    # Ten years of PO lines: lead times reach back for parts bought rarely;
    # everything else uses the recent window.
    recent = today - timedelta(days=round(history_months * 30.44))
    deep_df = timed("po_history", extract.po_history, erp, today - timedelta(days=3653))
    hist_df = deep_df[deep_df["created"] >= pd.Timestamp(recent)]
    price_df = timed("receipt_prices", extract.receipt_prices, erp, today - timedelta(days=1500))
    open_price_df = timed("open_po_prices", extract.open_po_prices, erp)
    dmr_df = timed("dmrs", extract.dmrs, erp, today - timedelta(days=1095))
    breaks_df = timed("price_breaks", extract.price_breaks, erp)
    make_cost_df = timed("make_costs", extract.make_costs, erp)
    wo_builds_df = timed("wo_builds", extract.wo_builds, erp, today - timedelta(days=1095))
    mpn_df = timed("mpns", extract.mpns, erp)
    usage = timed("usage", extract.usage, erp, today) if settings.use_safety_stock else {}

    parts = {
        r.part: Part(
            r.part,
            r.type,
            r.description,
            r.purchase_lt_bdays,
            r.mfg_lt_wdays,
            r.min_qty,
            r.mult_qty,
            r.unit_cost,
            r.buyer,
            r.yield_pct,
            pack_qty=(
                float(r.purchase_cnv)
                if r.type in settings.buy_types and float(r.purchase_cnv or 0) > 1
                else 0.0
            ),
            pack_uom=r.purchase_uom,
            safety_stock=float(r.safety_stock or 0.0),
        )
        for r in parts_df.itertuples(index=False)
    }
    # Make parts explode their real components (type code N by default);
    # bought and outside parts explode only the kit PK consigns to the vendor.
    since = today - timedelta(days=round(history_months * 30.44))
    moves_df = timed("consign_moves", extract.consign_moves, erp, since)
    po_parts_df = timed("po_parts", extract.po_parts, erp, since - timedelta(days=365))
    sub_df = timed("subcontract_reqs", extract.subcontract_reqs, erp, since)
    consigned, consign_evidence = consign.consigned_edges(moves_df, po_parts_df, sub_df, bom_df)
    # phantoms explode like make parts; netting passes their demand straight through
    make = {p for p, v in parts.items() if v.type in settings.make_types + settings.phantom_types}
    kept = bom_df[bom_df["type_code"].isin(settings.bom_type_codes) & bom_df["parent"].isin(make)]
    skipped_codes = (
        bom_df.loc[~bom_df["type_code"].isin(settings.bom_type_codes), "type_code"]
        .value_counts()
        .to_dict()
    )
    children = children_map(zip(kept["parent"], kept["component"], kept["qty_per"], strict=True))
    # A planned buy explodes a kit only if it goes to a vendor PK kits: the
    # part's most recent PO vendor (who a new buy would go to).
    kit_vendors = consign.kit_vendors(consign_evidence)
    last_vendor = {}
    for r in hist_df.sort_values("created").itertuples(index=False):
        if r.vendor_id:
            last_vendor[r.part] = r.vendor_id
    for parent, kit in consigned.items():
        if parent not in make:
            sent = consign.kit_for(parent, kit, last_vendor.get(parent, ""), kit_vendors)
            if sent:
                children[parent] = sent

    stock = supply.on_hand(stock_df)
    receipts = supply.open_receipts(po_df, wo_df, today)
    part_types = {p: v.type for p, v in parts.items()}
    so_demand, worklists = demand_mod.backlog_demand(
        so_df, settings, set(children), stock, part_types
    )
    wo_demand = demand_mod.wo_requirement_demand(req_df, today)
    sub_demand, sub_lines = consign.subcontract_demand(sub_df, today)

    buy = {p for p, v in parts.items() if v.type in settings.buy_types}
    classes = dict(zip(parts_df["part"], parts_df["class_code"], strict=True))
    lt_stats = leadtime.realized(
        deep_df,
        {p: parts[p].purchase_lt for p in buy},
        {p: classes.get(p, "") for p in buy},
        recent_since=recent,
    )
    lead = leadtime.for_netting(lt_stats)

    # Who a buy would go to: the vendor on the part's most recent PO (any
    # status), else an approved source -- by name, as people know them.
    names = dict(zip(vendors_df["vendor_id"], vendors_df["name"], strict=True))
    vendor_of = {}
    for r in pv_df.itertuples(index=False):
        vendor_of.setdefault(r.part, r.vendor_id)
    for r in hist_df.sort_values("created").itertuples(index=False):
        if r.vendor_id:
            vendor_of[r.part] = r.vendor_id
    vendor_name = {p: names.get(v, v) for p, v in vendor_of.items()}
    vendor_part_all = {}
    for r in pv_df.itertuples(index=False):
        if r.vendor_part and vendor_of.get(r.part) == r.vendor_id:
            vendor_part_all[r.part] = r.vendor_part

    # Shelf parts plan on their distributor's real delivery time, not MAX's.
    speed = shelf_mod.vendor_speed(deep_df, names)
    # no PO and no approved source, but the description names the store
    for p, info in parts.items():
        if info.type in settings.buy_types and not vendor_name.get(p):
            named = shelf_mod.vendor_in_description(
                info.description, settings, names.values(), speed
            )
            if named:
                vendor_name[p] = named
    shelf = shelf_mod.shelf_parts(parts, vendor_name, settings, speed)
    for p, v in shelf.items():
        days = speed.get(v, settings.shelf_default_bdays)
        lead[p] = (days, f"{v.title()} usually delivers in {days:g} working days")

    def lead_of(p):
        return lead.get(p, (parts[p].purchase_lt if p in parts else 0, ""))[0]

    kit_demand = consign.open_kit_demand(po_df, consigned, sub_lines, lead_of, today, kit_vendors)

    from .snapshot import so_rollups

    so_values, _ = so_rollups(so_df)
    t = time.time()
    gated = segment.gated_orders(so_df, children, settings, today)
    approved, used = segment.sources(pv_df, hist_df)
    segments = segment.classify(parts, lt_stats, approved, used, gated, so_values, settings)
    # Open receipts on these are bought ahead on purpose: "beyond_backlog",
    # never cancel candidates. Unproven long-lead parts too -- suggesting a
    # cancel on a part MAX says takes 300 days is the worse mistake.
    committed = {r["part"] for r in segments if r["segment"] in ("committed", "unproven_long")}
    timings["segment"] = round(time.time() - t, 2)
    t = time.time()
    # Replacements: plan the new part where orders/BOMs still name the old.
    plan_demands, plan_children, plan_stock, plan_receipts, replaced = supersede.apply(
        replacements or {},
        so_demand + wo_demand + sub_demand + kit_demand,
        children,
        stock,
        receipts,
    )
    result = plan(
        parts,
        plan_children,
        plan_demands,
        plan_stock,
        plan_receipts,
        settings,
        today,
        lead,
        committed,
        usage,
        no_stock,
        critical,
    )
    timings["netting"] = round(time.time() - t, 2)
    if settings.buy_everything:
        # a PO that lands before its order needs it is the point: no push-out advice
        result.exceptions = [e for e in result.exceptions if e.kind != "push_out_open_po"]
    shelf_orders = shelf_mod.shelf_orders(
        result.planned,
        shelf,
        parts,
        vendor_part_all,
        speed,
        today,
        date.max if settings.buy_everything else plus_workdays(today, 5),
    )

    # Committed supply: a 12-month plan for each committed part.
    committed_parts = [r["part"] for r in segments if r["segment"] == "committed"]
    months = committed_mod.monthly_requirement(
        committed_parts, so_df, children, parts, settings, today
    )
    # Book/Bill 2.0 pipeline: committed parts only, never the order-driven plan.
    pipeline = {"status": "off"}
    pipe_months = {}
    if settings.include_pipeline:
        try:
            lines_df = timed("pipeline_lines", extract.pipeline_lines, erp)
            pipe_df, pipeline = pipeline_mod.pipeline_demand(
                lines_df, set(parts), sku_map or {}, settings
            )
            pipeline["status"] = "ok"
            pipeline["mapped"] = len(sku_map or {})
            pipeline["proposals"] = _sku_proposals(erp, pipeline, parts, today, timed)
            pipe_months = committed_mod.monthly_requirement(
                committed_parts, pipe_df, children, parts, settings, today
            )
        except Exception as exc:  # noqa: BLE001 -- backlog-only plan still stands
            text = str(exc)
            no_access = any(
                k in text for k in ("permission", "not able to access", "denied", "4060", "916")
            )
            pipeline = {"status": "no_access" if no_access else "error", "error": text[:300]}
    # ECNs from Ron's ECN app: shown beside parts and as an alert; never
    # changes the plan.
    try:
        ecn = {
            "status": "ok",
            "rows": timed("ecn_parts", extract.ecn_parts, erp),
            "releases": timed("ecn_releases", extract.ecn_releases, erp),
        }
    except Exception as exc:  # noqa: BLE001 -- the plan stands without ECNs
        text = str(exc)
        no_access = any(
            k in text for k in ("permission", "not able to access", "denied", "4060", "916")
        )
        ecn = {"status": "no_access" if no_access else "error", "error": text[:300]}
    # Fix in MAX: records still naming an ECN-obsoleted part (needs pk_ecn).
    if ecn["status"] == "ok":
        fix_max = fix_max_mod.worklist(
            ecn["rows"],
            ecn["releases"],
            so_max,
            req_df,
            timed("ms_requirements", extract.ms_requirements, erp),
            children,
            set(result.demands),
            parts,
            replacements or {},
            today,
        )
    else:
        fix_max = {"status": ecn["status"]}
    for p, by_month in pipe_months.items():
        merged = months.setdefault(p, {})
        for m, q in by_month.items():
            merged[m] = merged.get(m, 0.0) + q
    open_by_part = {}
    for rc in receipts:
        if rc.kind == "po":
            open_by_part.setdefault(rc.part, []).append((rc.date, rc.qty, rc.ref))
    vendor_part = {}
    for r in pv_df.itertuples(index=False):
        if r.vendor_part and vendor_of.get(r.part) == r.vendor_id:
            vendor_part[r.part] = r.vendor_part
    committed_plans = []
    for p in committed_parts:
        cp = committed_mod.plan_part(
            p,
            parts[p],
            months.get(p, {}),
            lt_stats[p]["p80"],
            stock.get(p, 0.0),
            open_by_part.get(p, []),
            settings,
            today,
        )
        cp["vendor"] = vendor_name.get(p, "")
        cp["vendor_part"] = vendor_part.get(p, "")
        cp["buyer"] = parts[p].buyer
        cp["pipeline_12m"] = round(sum(pipe_months.get(p, {}).values()) * settings.growth_bias, 2)
        committed_plans.append(cp)

    # MAX's own MRP, for the part lookup only -- a failure here mustn't stop the plan
    try:
        max_mrp = timed("max_mrp", extract.max_mrp, erp)
    except Exception as exc:  # noqa: BLE001
        max_mrp = None
        timings["max_mrp_error"] = str(exc)[:200]

    delivery = analytics.vendor_delivery(
        deep_df, {p: v.purchase_lt for p, v in parts.items()}, names, today
    )
    return {
        "today": today,
        "settings": settings,
        "parts": parts,
        "children": plan_children,
        "stock": plan_stock,
        "receipts": plan_receipts,
        "lead_times": lt_stats,
        "result": result,
        "worklists": worklists,
        "load_slots": load_slots,
        "so_lines": so_df,
        "po_history": hist_df,
        "open_pos": po_df,
        "vendor_name": vendor_name,
        "vendor_names_by_id": names,
        "vendor_delivery": delivery,
        "bom_all": bom_df,
        "dmrs": dmr_df,
        "price_breaks": breaks_df,
        "make_costs": make_cost_df,
        "wo_builds": wo_builds_df,
        "mpns": mpn_df,
        "critical": set(critical or ()),
        "vendor_prices": vendor_price.build(
            price_df,
            open_price_df,
            names,
            {p: v.description for p, v in parts.items()},
            {r["vendor_id"]: r["on_time_pct"] for r in delivery.get("vendors", [])},
            today,
        ),
        "vendor_part": vendor_part_all,
        "segments": segments,
        "shelf": shelf,
        "shelf_orders": shelf_orders,
        "committed_plans": committed_plans,
        "pipeline": pipeline,
        "ecn": ecn,
        "replaced": replaced,
        "fix_max": fix_max,
        "type_fixes": type_fixes,
        "max_mrp": max_mrp,
        "consigned": consigned,
        "consign_evidence": consign_evidence,
        "bom_codes_skipped": skipped_codes,
        "timings": timings,
        "counts": {
            "so_lines": len(so_df),
            "so_demand": len(so_demand),
            "wo_requirements": len(wo_demand),
            "subcontract_reqs": len(sub_demand),
            "open_po_kits": len(kit_demand),
            "consigned_pairs": len(consign_evidence),
            "receipts": len(receipts),
            "planned": len(result.planned),
            "exceptions": len(result.exceptions),
        },
    }
