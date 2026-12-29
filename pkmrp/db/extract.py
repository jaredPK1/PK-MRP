"""Every ExactMAX query PK-MRP runs. Nothing else in the package writes SQL.

Each function takes an ErpClient (anything with .query(sql, params)) and
returns a DataFrame with clean, lower_snake column names. Text is RTRIMmed
in SQL; dates come back as pandas datetimes; quantities as floats.

Definitions follow CLAUDE.md, "Corrections to the table above":
  * open PO / open WO = STATUS_10 '3' (4 and 5 are done or zombies);
  * open customer backlog = SO_Detail STYPE 'CU', STATUS '3', DUEQTY > 0, on
    an open (STATUS_27 '3') order;
  * the BOM is the latest-effective row per (parent, component) -- an ECN
    leaves the old row and adds a later one -- and -FAMILY super-bills are
    not real builds;
  * cost is per stocking unit: COST_01 / CSTCNV_01;
  * on hand is Part_Stock, split nettable / non-nettable on NETFLG_06.

What is NOT decided here, on purpose: which SO date drives demand (all three
are returned), what the far-dated placeholder lines are, what TYPCDE_02 E/P/R
mean, which TYPE_01 codes to plan. Those are core/ or open questions.

The read-only guard forbids temp tables and variables, so each query stands
alone and joins happen in pandas.
"""

import pandas as pd

PARTS_SQL = """
SELECT RTRIM(PRTNUM_01) AS part,
       RTRIM(ISNULL(PMDES1_01, '')) AS description,
       RTRIM(TYPE_01) AS type,
       RTRIM(ISNULL(CLSCDE_01, '')) AS class_code,
       RTRIM(ISNULL(BUYER_01, '')) AS buyer,
       RTRIM(ISNULL(PLANID_01, '')) AS planner,
       ISNULL(PURLT_01, 0) AS purchase_lt_bdays,
       ISNULL(MFGLT_01, 0) AS mfg_lt_wdays,
       ISNULL(SAFSTK_01, 0) AS safety_stock,
       ISNULL(ONHAND_01, 0) AS onhand_master,
       ISNULL(NONNET_01, 0) AS nonnet_master,
       RTRIM(ISNULL(ORDPOL_01, '')) AS order_policy,
       ISNULL(MINQTY_01, 0) AS min_qty,
       ISNULL(MULQTY_01, 0) AS mult_qty,
       ISNULL(YIELD_01, 0) AS yield_pct,
       CASE WHEN ISNULL(CSTCNV_01, 0) = 0 THEN COST_01
            ELSE COST_01 / CSTCNV_01 END AS unit_cost,
       RTRIM(ISNULL(CSTUOM_01, '')) AS cost_uom,
       RTRIM(ISNULL(PURUOM_01, '')) AS purchase_uom,
       ISNULL(PURCNV_01, 1) AS purchase_cnv
FROM Part_Master
"""

BOM_SQL = """
SELECT parent, component, qty_per, type_code, effective FROM (
    SELECT RTRIM(PARPRT_02) AS parent, RTRIM(COMPRT_02) AS component,
           QTYPER_02 AS qty_per, RTRIM(ISNULL(TYPCDE_02, '')) AS type_code,
           EFFDTE_02 AS effective,
           ROW_NUMBER() OVER (PARTITION BY PARPRT_02, COMPRT_02
                              ORDER BY EFFDTE_02 DESC, MAXID DESC) AS rn
    FROM Product_Structure
    WHERE PARPRT_02 NOT LIKE '%-FAMILY'
) b
WHERE rn = 1 AND qty_per > 0
"""

OPEN_SO_SQL = """
SELECT RTRIM(d.ORDNUM_28) AS so, RTRIM(d.LINNUM_28) AS line,
       RTRIM(d.DELNUM_28) AS delivery, RTRIM(d.PRTNUM_28) AS part,
       d.DUEQTY_28 AS qty_due, d.CURQTY_28 AS qty_current,
       d.CURDUE_28 AS cur_due, d.CUSDUE_28 AS cus_due, d.ORGDUE_28 AS org_due,
       d.PRICE_28 AS unit_price, RTRIM(ISNULL(sm.CURR_27, '')) AS currency,
       RTRIM(sm.CUSTID_27) AS customer_id,
       RTRIM(ISNULL(cm.NAME_23, '')) AS customer,
       RTRIM(ISNULL(cm.CUSTYP_23, '')) AS customer_type,
       sm.ORDDTE_27 AS order_date
FROM SO_Detail d
JOIN SO_Master sm ON sm.ORDNUM_27 = d.ORDNUM_28
LEFT JOIN Customer_Master cm ON cm.CUSTID_23 = sm.CUSTID_27
WHERE d.STYPE_28 = 'CU' AND d.STATUS_28 = '3' AND d.DUEQTY_28 > 0
  AND sm.STATUS_27 = '3'
"""

STOCK_SQL = """
SELECT RTRIM(PRTNUM_06) AS part,
       SUM(CASE WHEN NETFLG_06 = 'Y' THEN QTYOH_06 ELSE 0 END) AS on_hand,
       SUM(CASE WHEN NETFLG_06 = 'Y' THEN ALLOC_06 ELSE 0 END) AS allocated,
       SUM(CASE WHEN NETFLG_06 = 'Y' AND QTYOH_06 - ALLOC_06 > 0
                THEN QTYOH_06 - ALLOC_06 ELSE 0 END) AS free,
       SUM(CASE WHEN NETFLG_06 = 'Y' THEN 0 ELSE QTYOH_06 END) AS non_nettable
FROM Part_Stock
GROUP BY PRTNUM_06
"""

# MAX writes the order for a bought part with a small BOM (type O: cables, lamp
# adapters) as an outside-processing order, TYPE_10 'SO' with a PO-style 70-number.
# It's supply like any PO: read as POs only, 53-0133-00G sat at the top of the
# buy list with 90 already on 70111682. Ones over 60 days past due are leftovers
# (2 of 250 never received) and aren't counted.
OPEN_PO_SQL = """
SELECT RTRIM(ORDNUM_10) AS po, RTRIM(LINNUM_10) AS line, RTRIM(DELNUM_10) AS delivery,
       RTRIM(PRTNUM_10) AS part, RTRIM(ISNULL(VENID_10, '')) AS vendor_id,
       RTRIM(ISNULL(BUYER_10, '')) AS buyer,
       CREDTE_10 AS created, ORGDUE_10 AS org_due, CURDUE_10 AS cur_due,
       ORGQTY_10 AS qty_ordered, CURQTY_10 AS qty_current, DUEQTY_10 AS qty_due
FROM Order_Master
WHERE STATUS_10 = '3' AND DUEQTY_10 > 0
  AND (TYPE_10 = 'PO'
       OR (TYPE_10 = 'SO' AND ORDNUM_10 LIKE '7%'
           AND CURDUE_10 >= DATEADD(day, -60, GETDATE())))
"""

OPEN_WO_SQL = """
SELECT RTRIM(ORDNUM_10) AS wo, RTRIM(PRTNUM_10) AS part, RTRIM(ORDER_10) AS internal_order,
       DUEQTY_10 AS qty_due, CURQTY_10 AS qty_current,
       CREDTE_10 AS created, ORGDUE_10 AS org_due, CURDUE_10 AS cur_due,
       RTRIM(ISNULL(ORDREF_10, '')) AS reference
FROM Order_Master
WHERE TYPE_10 = 'MF' AND STATUS_10 = '3' AND LINNUM_10 = '00' AND DELNUM_10 = '00'
"""

# Components still to issue to open work orders. Joined on ORDER_11 (the
# 12-character internal order), not ORDNUM_11. Subcontract requirements
# (ORDER_11 '70%') are excluded by the MF join.
WO_REQ_SQL = """
SELECT RTRIM(o.ORDNUM_10) AS wo, RTRIM(o.PRTNUM_10) AS parent,
       RTRIM(rd.PRTNUM_11) AS part,
       rd.CURQTY_11 AS qty_required, rd.ISSQTY_11 AS qty_issued,
       rd.CURQTY_11 - rd.ISSQTY_11 AS qty_open,
       rd.CURDUE_11 AS due
FROM Requirement_Detail rd
JOIN Order_Master o ON o.ORDER_10 = rd.ORDER_11
WHERE o.TYPE_10 = 'MF' AND o.STATUS_10 = '3'
  AND o.LINNUM_10 = '00' AND o.DELNUM_10 = '00'
  AND rd.CURQTY_11 > rd.ISSQTY_11
"""

# Every PO line created on or after ? with its receipts, for realized lead
# time and delivery performance. Any status: closed lines are the history.
# PO quantities are in stocking units but PO_Receipts.TNXQTY_55 is in the
# purchase unit (a 5,000 EA line of 100-packs receives 50), so receipts are
# scaled by PURCNV_01 -- unscaled, every pack line looked short-received
# and 1,607 closed lines dropped out of the lead-time history.
PO_HISTORY_SQL = """
WITH rec AS (
    SELECT ORDNUM_55, LINNUM_55, DELNUM_55,
           MIN(TNXDTE_55) AS first_receipt, MAX(TNXDTE_55) AS last_receipt,
           SUM(TNXQTY_55) AS qty_received, COUNT(*) AS receipts
    FROM PO_Receipts
    GROUP BY ORDNUM_55, LINNUM_55, DELNUM_55
)
SELECT RTRIM(o.ORDNUM_10) AS po, RTRIM(o.LINNUM_10) AS line, RTRIM(o.DELNUM_10) AS delivery,
       RTRIM(o.PRTNUM_10) AS part, RTRIM(ISNULL(o.VENID_10, '')) AS vendor_id,
       RTRIM(o.STATUS_10) AS status,
       o.CREDTE_10 AS created, o.ORGDUE_10 AS org_due, o.CURDUE_10 AS cur_due,
       o.ORGQTY_10 AS qty_ordered, o.CURQTY_10 AS qty_current,
       r.first_receipt, r.last_receipt,
       ISNULL(r.qty_received, 0) * ISNULL(NULLIF(pm.PURCNV_01, 0), 1) AS qty_received,
       ISNULL(r.receipts, 0) AS receipts
FROM Order_Master o
LEFT JOIN rec r ON r.ORDNUM_55 = o.ORDNUM_10 AND r.LINNUM_55 = o.LINNUM_10
               AND r.DELNUM_55 = o.DELNUM_10
LEFT JOIN Part_Master pm ON pm.PRTNUM_01 = o.PRTNUM_10
WHERE o.TYPE_10 = 'PO' AND o.CREDTE_10 >= ?
"""

# What PK paid, receipt by receipt, for vendor price trends. PO_Receipts
# counts packs (TNXQTY_55) and prices per pack (ORDCST_55, COST_55 = standard
# per pack), the same pack as the PO line's CSTCNV_10 -- a 1,000 EA line of
# 50-packs receives 20 at $3.77. Both are put per stocking unit here, so a
# price is comparable across PO lines and with open POs. Returns to the
# vendor (negative receipts, "DMR nnnnn") are dropped: they carry no price.
RECEIPT_PRICES_SQL = """
SELECT CAST(r.TNXDTE_55 AS date) AS date, RTRIM(r.ORDNUM_55) AS po, RTRIM(r.LINNUM_55) AS line,
       RTRIM(r.DELNUM_55) AS delivery, RTRIM(r.PRTNUM_55) AS part,
       RTRIM(ISNULL(r.VENID_55, '')) AS vendor_id,
       r.TNXQTY_55 * ISNULL(NULLIF(o.CSTCNV_10, 0), ISNULL(NULLIF(pm.PURCNV_01, 0), 1)) AS qty,
       r.ORDCST_55 / ISNULL(NULLIF(o.CSTCNV_10, 0), ISNULL(NULLIF(pm.PURCNV_01, 0), 1)) AS unit_price,
       r.COST_55 / ISNULL(NULLIF(o.CSTCNV_10, 0), ISNULL(NULLIF(pm.PURCNV_01, 0), 1)) AS std_cost,
       RTRIM(ISNULL(r.INVOICE_55, '')) AS invoice
FROM PO_Receipts r
LEFT JOIN Order_Master o ON o.ORDNUM_10 = r.ORDNUM_55 AND o.LINNUM_10 = r.LINNUM_55
                        AND o.DELNUM_10 = r.DELNUM_55
LEFT JOIN Part_Master pm ON pm.PRTNUM_01 = r.PRTNUM_55
WHERE RTRIM(r.TYPE_55) = 'PO' AND r.TNXQTY_55 > 0 AND r.ORDCST_55 > 0 AND r.TNXDTE_55 >= ?
"""

# The price on each open PO line, per stocking unit (COST_10 is per CSTCNV_10
# pack), with the standard cost to compare it to.
OPEN_PO_PRICES_SQL = """
SELECT RTRIM(o.ORDNUM_10) AS po, RTRIM(o.LINNUM_10) AS line, RTRIM(o.DELNUM_10) AS delivery,
       RTRIM(o.PRTNUM_10) AS part, RTRIM(ISNULL(o.VENID_10, '')) AS vendor_id,
       CAST(o.CREDTE_10 AS date) AS created, CAST(o.CURDUE_10 AS date) AS cur_due,
       o.DUEQTY_10 AS qty_due,
       o.COST_10 / ISNULL(NULLIF(o.CSTCNV_10, 0), 1) AS unit_price,
       CASE WHEN ISNULL(pm.CSTCNV_01, 0) = 0 THEN pm.COST_01
            ELSE pm.COST_01 / pm.CSTCNV_01 END AS std_cost
FROM Order_Master o
LEFT JOIN Part_Master pm ON pm.PRTNUM_01 = o.PRTNUM_10
WHERE o.TYPE_10 = 'PO' AND o.STATUS_10 = '3' AND o.DUEQTY_10 > 0 AND o.COST_10 > 0
"""

# Parts returned to the vendor (a negative receipt, REFDES "DMR nnnnn"), by
# vendor and part: PK's only vendor-quality record in MAX.
DMR_SQL = """
SELECT RTRIM(ISNULL(VENID_55, '')) AS vendor_id, RTRIM(PRTNUM_55) AS part,
       COUNT(*) AS returns, -SUM(TNXQTY_55) AS qty_returned
FROM PO_Receipts
WHERE RTRIM(TYPE_55) = 'PO' AND TNXQTY_55 < 0 AND TNXDTE_55 >= ?
GROUP BY VENID_55, PRTNUM_55
"""

# Quoted price breaks per part and vendor (up to three). COST*_07 is kept
# inconsistently -- per each on some rows, per pack on others -- so callers
# sanity-check it against what PK actually paid before using it.
PRICE_BREAKS_SQL = """
SELECT RTRIM(PRTNUM_07) AS part, RTRIM(VENID_07) AS vendor_id,
       BREAK1_07 AS break1, COST1_07 AS cost1, BREAK2_07 AS break2, COST2_07 AS cost2,
       BREAK3_07 AS break3, COST3_07 AS cost3
FROM Part_Vendor
WHERE BREAK2_07 > 0 AND COST2_07 > 0
"""

# Standard cost build-up for make-vs-buy, per stocking unit: material and
# labour roll-up and the labour hours behind it.
MAKE_COSTS_SQL = """
SELECT RTRIM(PRTNUM_01) AS part,
       MATL_01 / ISNULL(NULLIF(CSTCNV_01, 0), 1) AS material,
       LABOR_01 / ISNULL(NULLIF(CSTCNV_01, 0), 1) AS labor,
       HRS_01 / ISNULL(NULLIF(CSTCNV_01, 0), 1) AS hours
FROM Part_Master
WHERE TYPE_01 IN ('A', 'B')
"""

# Work orders PK has run, any status, by part since ? -- a bought part that
# shows up here has been built in-house (62-3850-00G on rework WOs).
WO_BUILDS_SQL = """
SELECT RTRIM(PRTNUM_10) AS part, COUNT(*) AS work_orders, SUM(CURQTY_10) AS qty_built,
       CAST(MAX(CREDTE_10) AS date) AS last_built
FROM Order_Master
WHERE TYPE_10 = 'MF' AND LINNUM_10 = '00' AND DELNUM_10 = '00' AND CREDTE_10 >= ?
GROUP BY PRTNUM_10
"""

# Real use per part: issues to work orders (I, returns net them) and
# shipments on sales orders (S), last 12 months and the 12 before. NOT E
# (cost revaluation -- same volume as I, doubles usage) or K/W.
USAGE_SQL = """
SELECT RTRIM(PRTNUM_15) AS part,
       SUM(CASE WHEN TNXDTE_15 >= ? THEN TNXQTY_15 ELSE 0 END) AS used_12m,
       SUM(CASE WHEN TNXDTE_15 < ? THEN TNXQTY_15 ELSE 0 END) AS used_prior_12m,
       CAST(MAX(TNXDTE_15) AS date) AS last_used
FROM Transaction_History
WHERE TNXCDE_15 IN ('I', 'S') AND TNXDTE_15 >= ?
GROUP BY PRTNUM_15
"""

# Manufacturer part numbers: MAX's MPN file plus the MPN and vendor SKU on
# each approved-vendor row. What the distributor checks and EOL matching
# look a part up by.
MPN_SQL = """
SELECT RTRIM(PRTNUM_49) AS part, RTRIM(MPNNUM_49) AS mpn, RTRIM(ISNULL(MPNMFG_49, '')) AS maker,
       '' AS vendor_id, 'mpn_file' AS source
FROM Mfg_Part_Master WHERE ISNULL(MPNNUM_49, '') <> ''
UNION ALL
SELECT RTRIM(PRTNUM_07), RTRIM(MFGPRT_07), RTRIM(ISNULL(MPNMFG_07, '')), RTRIM(VENID_07), 'vendor_mpn'
FROM Part_Vendor WHERE ISNULL(MFGPRT_07, '') <> ''
UNION ALL
SELECT RTRIM(PRTNUM_07), RTRIM(VENPRT_07), '', RTRIM(VENID_07), 'vendor_sku'
FROM Part_Vendor WHERE ISNULL(VENPRT_07, '') <> ''
"""

# Components PK sent to a vendor to build with (consigned kits): issues and
# transfers with no order number whose reference names a PO (70xxxxxx).
# Chad moves parts into an "OFFSITE @ vendor" location citing the PO, then
# issues them out of it when the boards come back -- or issues straight from
# a bin with the PO in REFDES. The PO number is parsed in pandas.
CONSIGN_MOVES_SQL = """
SELECT RTRIM(PRTNUM_15) AS component, RTRIM(TNXCDE_15) AS code, TNXQTY_15 AS qty,
       TNXDTE_15 AS moved, RTRIM(ISNULL(REFDES_15, '')) AS reference,
       RTRIM(ISNULL(STKID_15, '')) AS location
FROM Transaction_History
WHERE TNXCDE_15 IN ('I', 'T') AND RTRIM(ISNULL(ORDNUM_15, '')) = ''
  AND TNXDTE_15 >= ?
  AND REFDES_15 LIKE '%70[0-9][0-9][0-9][0-9][0-9][0-9]%'
"""

# What each PO (any order type: PO, SO subcontract, VO, NI) was buying.
PO_PARTS_SQL = """
SELECT DISTINCT RTRIM(ORDNUM_10) AS po, RTRIM(PRTNUM_10) AS parent,
       RTRIM(TYPE_10) AS order_type, RTRIM(ISNULL(VENID_10, '')) AS vendor_id
FROM Order_Master
WHERE ORDNUM_10 LIKE '70%' AND CREDTE_10 >= ?
"""

# MAX-native subcontract POs carry their components in Requirement_Detail
# (ORDER_11 '7...'). Every row since ? is evidence; open rows are demand.
SUBCONTRACT_REQ_SQL = """
SELECT RTRIM(o.ORDNUM_10) AS po, RTRIM(o.LINNUM_10) AS line, RTRIM(o.PRTNUM_10) AS parent,
       RTRIM(rd.PRTNUM_11) AS part, rd.CURQTY_11 - rd.ISSQTY_11 AS qty_open,
       rd.CURDUE_11 AS due, RTRIM(o.STATUS_10) AS status
FROM Requirement_Detail rd
JOIN Order_Master o ON o.ORDER_10 = rd.ORDER_11
WHERE rd.ORDER_11 LIKE '7%' AND o.CREDTE_10 >= ?
"""

# Book/Bill 2.0 pipeline (pk_sales on PK-SQL01), same definition as its own
# forecast (pk-sales-app migration 081, `pipe`): status new/open/needs_review/
# po_received, Forecast toggle on, no SO yet (SO'd bookings are already in the
# backlog), not a "Region Actuals" account. Columns per pk-sales-app's
# repositories; access is a GRANT on pk_sales (deploy/pk_sales_read_grant.sql).
PIPELINE_LINES_SQL = """
SELECT b.id AS booking_id, RTRIM(b.booking_number) AS booking, a.name AS customer,
       b.status AS status, b.probability_win AS p_win, b.probability_go AS p_go,
       b.billing_year AS bill_year, b.billing_month AS bill_month,
       li.id AS item_id, RTRIM(ISNULL(p.sku, '')) AS sku, li.description AS description,
       li.quantity AS qty, CAST(NULL AS int) AS option_of
FROM pk_sales.dbo.bookings b
JOIN pk_sales.dbo.accounts a ON a.id = b.account_id
JOIN pk_sales.dbo.booking_line_items li ON li.booking_id = b.id
LEFT JOIN pk_sales.dbo.products p ON p.id = li.product_id
WHERE b.status IN ('new', 'open', 'needs_review', 'po_received')
  AND b.forecast = 1
  AND (b.so_number IS NULL OR LTRIM(RTRIM(b.so_number)) = '')
  AND a.name NOT LIKE 'Region Actuals%'
UNION ALL
SELECT b.id, RTRIM(b.booking_number), a.name, b.status, b.probability_win, b.probability_go,
       b.billing_year, b.billing_month,
       o.id, RTRIM(ISNULL(p.sku, '')), o.option_name, o.quantity * li.quantity, li.id
FROM pk_sales.dbo.bookings b
JOIN pk_sales.dbo.accounts a ON a.id = b.account_id
JOIN pk_sales.dbo.booking_line_items li ON li.booking_id = b.id
JOIN pk_sales.dbo.booking_line_item_options o ON o.booking_line_item_id = li.id
LEFT JOIN pk_sales.dbo.products p ON p.id = o.product_id
WHERE b.status IN ('new', 'open', 'needs_review', 'po_received')
  AND b.forecast = 1
  AND (b.so_number IS NULL OR LTRIM(RTRIM(b.so_number)) = '')
  AND a.name NOT LIKE 'Region Actuals%'
"""

# Bookings that became SOs: what sales called each item, and what MAX put on
# the order. core/skumap.py learns pipeline_sku_map proposals from the pair.
BOOKED_SKUS_SQL = """
SELECT LTRIM(RTRIM(b.so_number)) AS so, RTRIM(ISNULL(p.sku, '')) AS sku,
       li.quantity AS qty
FROM pk_sales.dbo.bookings b
JOIN pk_sales.dbo.booking_line_items li ON li.booking_id = b.id
LEFT JOIN pk_sales.dbo.products p ON p.id = li.product_id
WHERE b.so_number IS NOT NULL AND LTRIM(RTRIM(b.so_number)) <> ''
UNION ALL
SELECT LTRIM(RTRIM(b.so_number)), RTRIM(ISNULL(p.sku, '')), o.quantity * li.quantity
FROM pk_sales.dbo.bookings b
JOIN pk_sales.dbo.booking_line_items li ON li.booking_id = b.id
JOIN pk_sales.dbo.booking_line_item_options o ON o.booking_line_item_id = li.id
LEFT JOIN pk_sales.dbo.products p ON p.id = o.product_id
WHERE b.so_number IS NOT NULL AND LTRIM(RTRIM(b.so_number)) <> ''
"""

BOOKED_SO_LINES_SQL = """
SELECT LTRIM(RTRIM(d.ORDNUM_28)) AS so, RTRIM(d.PRTNUM_28) AS part, d.CURQTY_28 AS qty
FROM SO_Detail d
WHERE d.STYPE_28 = 'CU' AND d.CURQTY_28 > 0
  AND LTRIM(RTRIM(d.ORDNUM_28)) IN (
      SELECT LTRIM(RTRIM(so_number)) FROM pk_sales.dbo.bookings
      WHERE so_number IS NOT NULL AND LTRIM(RTRIM(so_number)) <> '')
"""

# The last time each part was on a customer order (any status), so a
# proposal prefers the revision PK sells now over one retired years ago.
LAST_SOLD_SQL = """
SELECT RTRIM(PRTNUM_28) AS part, MAX(ORGDUE_28) AS last_sold
FROM SO_Detail
WHERE STYPE_28 = 'CU' AND CURQTY_28 > 0
GROUP BY RTRIM(PRTNUM_28)
"""

VENDORS_SQL = """
SELECT RTRIM(VENID_08) AS vendor_id, RTRIM(ISNULL(COMNAM_08, '')) AS name,
       RTRIM(ISNULL(STATUS_08, '')) AS status
FROM Vendor_Master
"""

PART_VENDORS_SQL = """
SELECT RTRIM(PRTNUM_07) AS part, RTRIM(VENID_07) AS vendor_id,
       RTRIM(ISNULL(VENPRT_07, '')) AS vendor_part,
       RTRIM(ISNULL(PREFER_07, '')) AS preferred, RTRIM(ISNULL(STATUS_07, '')) AS status
FROM Part_Vendor
"""

# ECNs from Ron's ECN app (pk_ecn on PK-SQL01) -- the source of truth for
# engineering changes. Every part row on an open ECN, plus each part's latest
# closed row when that row set the revision to ZZ (obsolete); a later closed
# ECN that changes the part again means it isn't obsolete any more.
# Access is a GRANT on pk_ecn (deploy/pk_ecn_read_grant.sql).
ECN_PARTS_SQL = """
SELECT part, ecn, status, originator, opened, closed, old_rev, new_rev, change, summary, blocker
FROM (
    SELECT RTRIM(p.part_number) AS part, RTRIM(e.ecn_no) AS ecn, e.status,
           ISNULL(e.originator, '') AS originator,
           e.date_opened AS opened, e.date_closed AS closed,
           RTRIM(ISNULL(p.old_rev, '')) AS old_rev, RTRIM(ISNULL(p.new_rev, '')) AS new_rev,
           LEFT(ISNULL(p.change_desc, ''), 400) AS change,
           LEFT(ISNULL(e.summary, ''), 400) AS summary,
           LEFT(ISNULL(e.action_blocker, ''), 200) AS blocker,
           CASE WHEN e.status = 'Closed' THEN ROW_NUMBER() OVER (
               PARTITION BY p.part_number, CASE WHEN e.status = 'Closed' THEN 1 ELSE 0 END
               ORDER BY COALESCE(e.date_closed, e.date_opened) DESC, e.ecn_no DESC) END AS closed_rank
    FROM pk_ecn.dbo.ecn_part p
    JOIN pk_ecn.dbo.ecn e ON e.ecn_no = p.ecn_no
    WHERE p.part_number IS NOT NULL AND e.status <> 'Cancelled'
) x
WHERE status <> 'Closed' OR (closed_rank = 1 AND new_rev = 'ZZ')
"""

# Open master-schedule (forecast) entries' requirement rows -- for Fix in MAX:
# MS entries copy the planning bill when exploded, so they keep naming a part
# the bill has since replaced.
MS_REQ_SQL = """
SELECT RTRIM(o.ORDNUM_10) AS ms, RTRIM(o.PRTNUM_10) AS parent,
       RTRIM(ISNULL(o.ORDREF_10, '')) AS reference,
       RTRIM(rd.PRTNUM_11) AS part, RTRIM(rd.ORDNUM_11) AS req_order,
       RTRIM(rd.LINNUM_11) AS line, RTRIM(rd.DELNUM_11) AS delivery,
       rd.CURQTY_11 - rd.ISSQTY_11 AS qty_open, rd.CURDUE_11 AS due
FROM Requirement_Detail rd
JOIN Order_Master o ON o.ORDER_10 = rd.ORDER_11
WHERE o.TYPE_10 = 'MS' AND o.STATUS_10 = '3' AND rd.TYPE_11 = 'RQ' AND rd.STATUS_11 = '3'
  AND rd.CURQTY_11 > rd.ISSQTY_11
"""

# Parts a closed ECN released alongside one it obsoleted, with the same base
# part number (00-2930-00G -> 00-2930-01G on ECN 126056): the likely
# replacement, offered on Fix in MAX -- a suggestion, never applied.
ECN_RELEASES_SQL = """
SELECT DISTINCT RTRIM(z.part_number) AS obsolete, RTRIM(r.part_number) AS released,
       RTRIM(z.ecn_no) AS ecn
FROM pk_ecn.dbo.ecn_part z
JOIN pk_ecn.dbo.ecn_part r ON r.ecn_no = z.ecn_no AND r.part_number <> z.part_number
     AND LEFT(r.part_number, 8) = LEFT(z.part_number, 8)
     AND RTRIM(ISNULL(r.new_rev, '')) NOT IN ('ZZ', 'NC', '', '-')
JOIN pk_ecn.dbo.ecn e ON e.ecn_no = z.ecn_no
WHERE RTRIM(ISNULL(z.new_rev, '')) = 'ZZ' AND e.status = 'Closed' AND z.part_number IS NOT NULL
"""

# MAX's own MRP, for the part lookup's side-by-side -- never planned from.
# Its planned orders (TYPE_10 'PL', STATUS_10 1; ORDNUM 49xxxxxx) are MAX's
# "buy/make this" quantities.
MAX_PLANNED_SQL = """
SELECT RTRIM(ORDNUM_10) AS ord, RTRIM(PRTNUM_10) AS part, DUEQTY_10 AS qty,
       CURDUE_10 AS due, RTRIM(ISNULL(ORDREF_10, '')) AS reference
FROM Order_Master
WHERE TYPE_10 = 'PL' AND STATUS_10 = '1' AND DUEQTY_10 > 0
"""

# Every open requirement MAX nets against a part, with what it comes from:
# CU = a sales-order line, MF = an open WO, PL = one of MAX's own planned
# orders for the parent (for a PCA, 96% of MAX's demand on 11-06), MS = a
# master-schedule (forecast) entry. Joined on ORDER_11 like WO_REQ_SQL.
MAX_DEMAND_SQL = """
SELECT RTRIM(rd.PRTNUM_11) AS part, rd.CURDUE_11 AS due, rd.CURQTY_11 - rd.ISSQTY_11 AS qty,
       RTRIM(o.TYPE_10) AS source, RTRIM(o.ORDNUM_10) AS ord, RTRIM(o.PRTNUM_10) AS parent,
       RTRIM(ISNULL(o.ORDREF_10, '')) AS reference
FROM Requirement_Detail rd
JOIN Order_Master o ON o.ORDER_10 = rd.ORDER_11
WHERE rd.CURQTY_11 > rd.ISSQTY_11 AND o.STATUS_10 IN ('1', '3')
"""

# MAX's action messages from its last MRP run (Less than Leadtime, Couldn't
# Pull In, ...). MAX keeps dated copies; MRP_Explosion is the current one.
MAX_ACTIONS_SQL = """
SELECT RTRIM(PRTNUM_20) AS part, CURDUE_20 AS due, RESDTE_20 AS resched,
       RTRIM(EXCDSC_20) AS message, RTRIM(ORDER_20) AS ord, RTRIM(TYPE_20) AS order_type,
       DUEQTY_20 AS qty, MRPDTE_20 AS run_date
FROM MRP_Explosion
"""

ALL_SQL = {
    "parts": PARTS_SQL,
    "bom": BOM_SQL,
    "open_so_lines": OPEN_SO_SQL,
    "stock": STOCK_SQL,
    "open_pos": OPEN_PO_SQL,
    "open_wos": OPEN_WO_SQL,
    "wo_requirements": WO_REQ_SQL,
    "po_history": PO_HISTORY_SQL,
    "receipt_prices": RECEIPT_PRICES_SQL,
    "dmrs": DMR_SQL,
    "price_breaks": PRICE_BREAKS_SQL,
    "make_costs": MAKE_COSTS_SQL,
    "wo_builds": WO_BUILDS_SQL,
    "mpns": MPN_SQL,
    "usage": USAGE_SQL,
    "open_po_prices": OPEN_PO_PRICES_SQL,
    "consign_moves": CONSIGN_MOVES_SQL,
    "pipeline_lines": PIPELINE_LINES_SQL,
    "booked_skus": BOOKED_SKUS_SQL,
    "booked_so_lines": BOOKED_SO_LINES_SQL,
    "last_sold": LAST_SOLD_SQL,
    "po_parts": PO_PARTS_SQL,
    "subcontract_reqs": SUBCONTRACT_REQ_SQL,
    "vendors": VENDORS_SQL,
    "part_vendors": PART_VENDORS_SQL,
    "ecn_parts": ECN_PARTS_SQL,
    "ecn_releases": ECN_RELEASES_SQL,
    "ms_requirements": MS_REQ_SQL,
    "max_planned": MAX_PLANNED_SQL,
    "max_demand": MAX_DEMAND_SQL,
    "max_actions": MAX_ACTIONS_SQL,
}

_DATES = {
    "moved",
    "effective",
    "cur_due",
    "cus_due",
    "org_due",
    "order_date",
    "created",
    "due",
    "first_receipt",
    "last_receipt",
    "last_sold",
    "opened",
    "closed",
    "date",
    "last_built",
    "last_used",
    "resched",
    "run_date",
}
_TEXT = {
    "part",
    "description",
    "type",
    "class_code",
    "buyer",
    "planner",
    "order_policy",
    "cost_uom",
    "purchase_uom",
    "parent",
    "component",
    "type_code",
    "so",
    "line",
    "delivery",
    "currency",
    "customer_id",
    "customer",
    "customer_type",
    "po",
    "vendor_id",
    "wo",
    "internal_order",
    "reference",
    "status",
    "name",
    "vendor_part",
    "preferred",
    "code",
    "location",
    "order_type",
    "booking",
    "sku",
    "ecn",
    "originator",
    "old_rev",
    "new_rev",
    "change",
    "summary",
    "blocker",
    "ms",
    "req_order",
    "obsolete",
    "released",
    "invoice",
    "mpn",
    "maker",
    "source",
    "ord",
    "message",
}


def _clean(df):
    """Dates to datetimes, numbers to floats, text left as text."""
    for col in df.columns:
        if col in _DATES:
            df[col] = pd.to_datetime(df[col], errors="coerce")
        elif col not in _TEXT:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    return df


def _run(erp, name, params=None):
    return _clean(erp.query(ALL_SQL[name], params))


def parts(erp):
    """Every part with its MAX planning parameters; unit_cost per stocking unit."""
    return _run(erp, "parts")


def bom(erp):
    """Single-level BOM edges, latest-effective row per (parent, component)."""
    return _run(erp, "bom")


def open_so_lines(erp):
    """Open customer backlog lines with all three due dates."""
    return _run(erp, "open_so_lines")


def stock(erp):
    """On hand per part from Part_Stock, nettable and non-nettable apart."""
    return _run(erp, "stock")


def open_pos(erp):
    """Open PO and outside-processing lines (status 3, quantity still due)."""
    return _run(erp, "open_pos")


def open_wos(erp):
    """Open work orders (status 3)."""
    return _run(erp, "open_wos")


def wo_requirements(erp):
    """Components still to issue to open work orders."""
    return _run(erp, "wo_requirements")


def po_history(erp, since):
    """PO lines created on or after `since` (a date), with their receipts."""
    return _run(erp, "po_history", [since])


def receipt_prices(erp, since):
    """Every priced PO receipt since `since`, per stocking unit."""
    return _run(erp, "receipt_prices", [since])


def open_po_prices(erp):
    """The price on each open PO line, per stocking unit, with standard cost."""
    return _run(erp, "open_po_prices")


def max_mrp(erp):
    """MAX's own MRP output: planned orders, demand by source, action messages."""
    return {
        "planned": _run(erp, "max_planned"),
        "demand": _run(erp, "max_demand"),
        "actions": _run(erp, "max_actions"),
    }


def dmrs(erp, since):
    """Returns to the vendor (negative receipts) by vendor and part since `since`."""
    return _run(erp, "dmrs", [since])


def price_breaks(erp):
    """Quoted price breaks per part and vendor (Part_Vendor)."""
    return _run(erp, "price_breaks")


def make_costs(erp):
    """Material, labour and hours in each part's standard cost, per stocking unit."""
    return _run(erp, "make_costs")


def wo_builds(erp, since):
    """Work orders run per part since `since`, any status."""
    return _run(erp, "wo_builds", [since])


def usage(erp, today):
    """{part: (used last 12 months, used the 12 before, last use date)}."""
    from datetime import timedelta

    from ..core.calendar import as_date

    year, two = today - timedelta(days=365), today - timedelta(days=730)
    df = _run(erp, "usage", [year, year, two])
    return {
        r.part: (max(float(r.used_12m or 0), 0.0), max(float(r.used_prior_12m or 0), 0.0),
                 as_date(r.last_used))
        for r in df.itertuples(index=False)
    }


def mpns(erp):
    """Manufacturer part numbers and vendor SKUs per part."""
    return _run(erp, "mpns")


def vendors(erp):
    return _run(erp, "vendors")


def part_vendors(erp):
    """Approved sources per part (Part_Vendor), not who PK actually buys from."""
    return _run(erp, "part_vendors")


def consign_moves(erp, since):
    """Issues/transfers to vendors citing a PO, with the PO number parsed."""
    df = _run(erp, "consign_moves", [since])
    df["po"] = df["reference"].str.extract(r"(70\d{6})", expand=False)
    return df


def po_parts(erp, since):
    """{po -> parent part} for every 70- order created since `since`."""
    return _run(erp, "po_parts", [since])


def subcontract_reqs(erp, since):
    """Component requirements on subcontract POs created since `since`."""
    return _run(erp, "subcontract_reqs", [since])


def pipeline_lines(erp):
    """Open Book/Bill 2.0 bookings' line items and options, with their SKUs.
    Raises if the login has no access to pk_sales -- the caller decides."""
    return _run(erp, "pipeline_lines")


def booked_skus(erp):
    """Sales SKUs on bookings that became SOs, with the SO number."""
    return _run(erp, "booked_skus")


def booked_so_lines(erp):
    """MAX customer-order lines on the SOs Book/Bill 2.0 bookings name."""
    return _run(erp, "booked_so_lines")


def ecn_parts(erp):
    """Open-ECN part rows and ECN-obsoleted parts from Ron's ECN app.
    Raises if the login has no access to pk_ecn -- the caller decides."""
    return _run(erp, "ecn_parts")


def ecn_releases(erp):
    """(obsolete, released, ecn): parts a closed ECN released beside one it
    obsoleted, same base number. Raises without pk_ecn access."""
    return _run(erp, "ecn_releases")


def ms_requirements(erp):
    """Open requirement rows of open master-schedule (forecast) entries."""
    return _run(erp, "ms_requirements")


def last_sold(erp):
    """Each part's latest customer-order due date."""
    return _run(erp, "last_sold")
