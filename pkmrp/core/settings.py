"""Planning settings. Defaults here; the stored copy (mrp_settings in PK_Ops)
overrides them once the store exists.

Several defaults are open questions for Jared -- they are marked OPEN and
chosen to be conservative and visible rather than clever.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PlanSettings:
    # Which SO date places backlog demand in time. OPEN: CUSDUE_28 is
    # rewritten to the planned ship date, CURDUE_28 is MAX's current due;
    # PK Dispatch's Planning lists use CUSDUE, so this does too until decided.
    demand_date: str = "cus_due"

    # A line due in this year or later is unscheduled demand parked on a
    # placeholder date (2032-34 year-ends): kept off the time-phased plan and
    # put on a worklist. Same rule as Control Tower's Orders page.
    unscheduled_from_year: int = 2030

    # Lines parked that way (CURDUE 2030+) are planned into the first month
    # with room under Control Tower's Load Plan caps (core/load_plan.py)
    # instead of on CUSDUE, which still holds the customer's ask.
    load_plan_slotting: bool = True
    load_revenue_cap: float = 5_000_000.0  # Load Plan default; unit caps in load_plan.MODEL_CAPS
    load_horizon_months: int = 36

    # Product_Structure.TYPCDE_02 codes that are real components. OPEN: 'N'
    # is 432K rows and what existing code uses; 'E' (20K), 'P', 'R' and blank
    # are unexplained, so they are left out and counted on the worklist.
    bom_type_codes: tuple = ("N",)

    # Part_Master.TYPE_01: A = make (explode through), B = buy (plan
    # purchases). Types not mapped below (Y bulk, X labels/docs, T tools,
    # M, ...) are not planned; a shortage on one is reported, not ordered.
    make_types: tuple = ("A",)
    buy_types: tuple = ("B",)

    # MAX types planned as make or buy (core/part_types.py). Code_Master has
    # no decode; read from history 2026-11-16: S = a sub-assembly PK builds
    # on work orders (2302 cell guides, 125mm tank head); O = a bought part
    # that also carries a small BOM (2300 motor cables, lamp adapter).
    type_map: tuple = (("S", "A"), ("O", "B"))

    # P = phantom: never stocked or built on its own work order. What stock
    # doesn't cover passes straight to its BOM on the date it's needed (2650
    # foundations, 8000 laser common-parts kits). MAX does the same, but only
    # when the parent WO is released -- too late to buy for.
    phantom_types: tuple = ("P",)

    # Parts MAX has typed wrong: planned as the given type until MAX is
    # corrected, and listed on Fix in MAX. (part, planning type, why)
    type_overrides: tuple = (
        (
            "35-0009-01G",
            "B",
            "Set up as make, but has no BOM and has never been built on a work order "
            "— it's bought, so neither MAX nor anyone's list ever orders it.",
        ),
    )

    # Printed-on-demand documentation, never bought or built as stock.
    doc_prefixes: tuple = ("90-", "97-")

    # MAX's safety stock (SAFSTK_01) on bought parts is kept as a floor:
    # netted after every booked demand, like MAX's own MRP, and any shortfall
    # becomes a "place now" buy ranked after the buys that protect an order.
    # Make parts' safety stock is not planned yet (it would explode BOMs).
    use_safety_stock: bool = True
    # ...judged first (core/safety.py): ignored on held / replaced / maker-
    # obsolete / dormant parts, capped at this many months of real use.
    safety_stock_max_months: float = 6.0

    # MAX's master-schedule (-FAMILY) entries double-count booked orders.
    include_master_schedule: bool = False

    # An open receipt that won't be needed for this many calendar days after
    # it lands is a push-out candidate.
    push_out_days: int = 30

    # Until core/segment.py exists: a part whose lead time is at least this
    # many business days (~90 calendar) is bought ahead of the backlog on
    # purpose, so an open receipt no backlog line needs is "covering beyond
    # the backlog", not a cancel candidate. The 370-day FPGA's 290 units on
    # order were placed for demand past the backlog horizon.
    committed_lead_bdays: int = 63

    # Segmentation (core/segment.py). Calendar days.
    committed_p80_days: int = 90
    single_source_days: int = 60
    single_source_gate: float | None = None  # off: see core/segment.py

    # Committed supply (core/committed.py).
    growth_bias: float = 1.0  # scales the 12-month requirement (backlog + pipeline)
    include_pipeline: bool = True  # Book/Bill 2.0 bookings, committed parts only
    pipeline_use_go: bool = False  # weight by win x go (Book/Bill uses win only)
    service_factor: float = 1.65  # ~95% cycle service on the buffer

    # Shelf parts (core/shelf.py): cheap things catalog distributors ship in
    # days. Planned on the vendor's measured delivery time, kept off the
    # ranked buys and Overbuys, ordered as one cart per vendor.
    shelf_vendors: tuple = (
        "MCMASTER",
        "DIGIKEY",
        "DIGI-KEY",
        "MOUSER",
        "NEWARK",
        "GRAINGER",
        "FASTENAL",
        "ULINE",
        "AMAZON",
        "WEBSTAURANT",
        "ZORO",
    )
    shelf_max_unit_cost: float = 50.0
    shelf_default_bdays: int = 5  # when a shelf vendor has too little history
    # Any vendor PK's own POs show delivering this fast (median, 10+ fully
    # received lines over ten years) is a shelf vendor too: Webstaurant,
    # Amazon Business, Zoro... At 10 days it caught Protolabs and OZ Optics.
    shelf_fast_bdays: float = 6

    # Machine shops (make-to-print): every lot carries a setup charge, so a
    # one-piece order costs several times the lot price (Duyck, 11-09:
    # 62-1132-01G $714.32 for one, $113.29 each for ten). Their buys are
    # sized with OrderPolicy.setup_order_cost and a safety-stock-only top-up
    # waits for the part's next booked buy (core/order_qty.py). Matched on
    # the vendor name; the top 62-/63-/64- vendors by PO lines since 2024-11.
    setup_vendors: tuple = (
        "DUYCK",
        "AMERICAN METAL SPECIALTIES",
        "KJS MACHINING",
        "QPD",
        "EAGLE PRECISION",
        "XOMETRY",
        "JC CUSTOM MACHINING",
        "RAMS HEAD",
        "ANDERSON MACHINE",
        "A-1 PRECISION",
        "M.K. TOOLING",
        "AMERICAN PRECISION",
        "SEUBERT",
        "FAHLGREN",
        "T & G ENGINEERING",
        "WESTERN PRECISION",
    )

    # Buy everything now (Jared, 2026-12-29): every list shows each part's full
    # shortage for the whole backlog plus the safety stock PK-MRP holds,
    # whatever its order-by date, instead of the next five working days sized
    # to a stretch of weeks. Order-by dates still rank the list. False goes
    # back to paced buying.
    buy_everything: bool = True

    # Respect MAX's order modifiers on planned orders.
    use_min_mult_qty: bool = True

    # Part classes switched to live (buyers act on them). Empty = all shadow.
    live_classes: tuple = field(default_factory=tuple)
