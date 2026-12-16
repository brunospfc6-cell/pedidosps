from __future__ import annotations

import json
import re
from datetime import date

from fastapi import HTTPException

from . import db
from .calc import build_memo, compute_odc
from .config import CONTACT_ORIGINS, DEFAULT_HUBGOV_PCT, MIN_NET_BRL


def normalize_terms(data, default_days=30):
    text = (data.get("payment_terms") or "").strip()
    days = data.get("payment_term_days")
    try:
        days = int(days) if days not in (None, "") else None
    except (TypeError, ValueError):
        days = None
    if not text and days:
        text = f"{days} dias"
    if days is None:
        m = re.search(r"\d+", text or "")
        days = int(m.group(0)) if m else default_days
    return text, days


def flag_prorata(data) -> int:
    v = data.get("prorata")
    return 1 if v in (True, 1, "1", "true", "on", "yes") else 0


def pad(n: int, width: int = 6) -> str:
    return str(n).zfill(width)


def next_number(conn, name: str) -> tuple[int, str]:
    conn.execute("UPDATE document_counters SET last_value = last_value + 1 WHERE name = ?", (name,))
    seq = conn.execute("SELECT last_value FROM document_counters WHERE name = ?", (name,)).fetchone()["last_value"]
    prefix = "ODC" if name == "odc" else "PV"
    return seq, f"{prefix}-{pad(seq)}"


def preview_number(conn, name: str) -> str:
    last = conn.execute("SELECT last_value FROM document_counters WHERE name = ?", (name,)).fetchone()
    nxt = (last["last_value"] if last else 0) + 1
    prefix = "ODC" if name == "odc" else "PV"
    return f"{prefix}-{pad(nxt)}"


def upsert_client(conn, user_id: int, data: dict) -> int:
    csn = (data.get("client_csn") or "").strip()
    existing = conn.execute("SELECT id FROM clients WHERE lower(csn) = lower(?)", (csn,)).fetchone()
    fields = (
        data.get("client_name", "").strip(),
        data.get("client_document", "").strip(),
        (data.get("client_email") or "").strip() or None,
        (data.get("client_manager") or "").strip() or None,
        (data.get("client_phone") or "").strip() or None,
    )
    if existing:
        conn.execute(
            """UPDATE clients SET name=?, document=?, email=?, manager_name=?, phone=?,
               updated_at=datetime('now') WHERE id=?""",
            (*fields, existing["id"]),
        )
        return existing["id"]
    cur = conn.execute(
        """INSERT INTO clients (csn, name, document, email, manager_name, phone, created_by)
           VALUES (?,?,?,?,?,?,?)""",
        (csn, *fields, user_id),
    )
    return cur.lastrowid


def apply_credit_lines(data: dict) -> list[dict]:
    """Soma as NFs informadas. Pedidos antigos, sem a lista, continuam com um único valor."""
    raw = data.get("credit_uses")
    lines = []
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            nf = str(row.get("nf") or "").strip()
            try:
                amount = round(float(row.get("amount") or 0), 2)
            except (TypeError, ValueError):
                amount = 0.0
            if not nf and amount <= 0:
                continue
            lines.append({"nf": nf, "amount": amount})
    if not lines and float(data.get("credit_used") or 0) > 0:
        lines = [{"nf": str(data.get("credit_nf") or "").strip(), "amount": round(float(data.get("credit_used") or 0), 2)}]
    data["credit_uses"] = lines
    data["credit_used"] = round(sum(line["amount"] for line in lines), 2)
    data["credit_nf"] = "; ".join(line["nf"] for line in lines if line["nf"]) or None
    return lines


def validate_odc(data: dict, calc: dict, finalize: bool, conn=None):
    if finalize and calc["below_minimum"]:
        raise HTTPException(400, f"O valor líquido não pode ser inferior a R$ {MIN_NET_BRL:.2f} ao utilizar crédito Pars.")
    if data.get("client_type") == "governo" and finalize and float(data.get("hubgov_credit_pct") or 0) < 8:
        raise HTTPException(400, "Pedidos de governo devem gerar no mínimo 8% de crédito Pars.")
    used = float(data.get("credit_used") or 0)
    uses = data.get("credit_uses") or []
    if used > 0 and any(not line.get("nf") for line in uses):
        raise HTTPException(400, "Informe a nota fiscal de cada crédito utilizado.")
    if used > 0 and not (data.get("credit_nf") or "").strip():
        raise HTTPException(400, "Informe a nota fiscal que gerou o crédito Pars utilizado.")
    if used > 0 and conn is not None:
        remaining = credit_summary(conn)["remaining"]
        odc_id = data.get("id")
        if odc_id:
            prev = conn.execute(
                "SELECT COALESCE(SUM(amount),0) AS n FROM hubgov_ledger WHERE purchase_order_id=? AND kind='used'",
                (odc_id,),
            ).fetchone()["n"]
            remaining += float(prev or 0)
        if used > remaining + 0.009:
            raise HTTPException(
                400,
                f"Crédito insuficiente. Disponível para uso: R$ {remaining:,.2f} "
                "(créditos recém-gerados precisam ser habilitados pelo administrador).".replace(",", "X").replace(".", ",").replace("X", "."),
            )
        balances = {
            r["nf_number"]: float(r["rem"] or 0)
            for r in conn.execute(
                """SELECT nf_number,
                          SUM(CASE WHEN kind='generated' THEN amount ELSE -amount END) AS rem
                   FROM hubgov_ledger
                   WHERE nf_number IS NOT NULL AND nf_number != ''
                   GROUP BY nf_number"""
            )
        }
        if odc_id:
            for prev_line in conn.execute(
                "SELECT nf_number, amount FROM hubgov_ledger WHERE purchase_order_id=? AND kind='used'",
                (odc_id,),
            ):
                if prev_line["nf_number"]:
                    balances[prev_line["nf_number"]] = balances.get(prev_line["nf_number"], 0) + float(prev_line["amount"] or 0)
        by_nf: dict[str, float] = {}
        for line in uses:
            by_nf[line["nf"]] = by_nf.get(line["nf"], 0) + float(line["amount"])
        for nf, amount in by_nf.items():
            if nf in balances and amount > balances[nf] + 0.009:
                raise HTTPException(400, f"Saldo insuficiente na NF {nf}.")
    if data.get("license_delivery") == "agendada" and not data.get("activation_date"):
        raise HTTPException(400, "Informe a data de ativação das licenças.")
    if data.get("sale_kind") == "renovacao" and not (data.get("renewal_contracts") or "").strip():
        raise HTTPException(400, "Informe o(s) número(s) de contrato que está(ão) sendo renovado(s).")
    if not data.get("items"):
        raise HTTPException(400, "Inclua ao menos um produto.")
    if not (data.get("client_csn") and data.get("client_name") and data.get("client_document")):
        raise HTTPException(400, "Informe CSN, nome e documento do cliente.")
    if float(data.get("dollar_rate") or 0) <= 0:
        raise HTTPException(400, "Informe o câmbio do dia.")


def odc_with_items(conn, odc_id: int) -> dict | None:
    order = db.one(
        conn.execute(
            """SELECT po.*, s.name AS supplier_name
               FROM purchase_orders po JOIN suppliers s ON s.id = po.supplier_id
               WHERE po.id = ?""",
            (odc_id,),
        )
    )
    if not order:
        return None
    order["items"] = db.rows(
        conn.execute("SELECT * FROM purchase_order_items WHERE purchase_order_id = ? ORDER BY id", (odc_id,))
    )
    order["hubgov"] = db.one(
        conn.execute(
            """SELECT * FROM hubgov_ledger
               WHERE purchase_order_id = ? AND kind = 'generated'
               ORDER BY id DESC LIMIT 1""",
            (odc_id,),
        )
    )
    raw = order.get("credit_uses")
    parsed = None
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
    if isinstance(parsed, list) and parsed:
        order["credit_uses"] = parsed
    elif float(order.get("credit_used") or 0) > 0 or order.get("credit_nf"):
        order["credit_uses"] = [{"nf": order.get("credit_nf") or "", "amount": float(order.get("credit_used") or 0)}]
    else:
        order["credit_uses"] = []
    return order


def _extra_odc_ids(raw, primary) -> list[int]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    ids = []
    primary = int(primary)
    for item in parsed:
        try:
            n = int(item)
        except (TypeError, ValueError):
            continue
        if n and n != primary and n not in ids:
            ids.append(n)
    return ids


def sales_odc_ids(order: dict) -> list[int]:
    primary = int(order["purchase_order_id"])
    return [primary] + _extra_odc_ids(order.get("linked_odc_ids"), primary)


def _same_client(a: dict, b: dict) -> bool:
    doc_a = re.sub(r"\D", "", a.get("client_document") or "")
    doc_b = re.sub(r"\D", "", b.get("client_document") or "")
    if doc_a and doc_a == doc_b:
        return True
    csn_a = (a.get("client_csn") or "").strip().lower()
    csn_b = (b.get("client_csn") or "").strip().lower()
    return bool(csn_a and csn_a == csn_b)


def load_sales_odcs(conn, ids: list[int]) -> list[dict]:
    orders = []
    for odc_id in ids:
        po = odc_with_items(conn, int(odc_id))
        if not po:
            raise HTTPException(404, "Ordem de compra não encontrada.")
        if po["status"] in ("cancelado", "rascunho"):
            raise HTTPException(400, f"A ordem {po['number']} não pode entrar no pedido de venda.")
        orders.append(po)
    base = orders[0]
    for po in orders[1:]:
        if po["client_type"] != base["client_type"]:
            raise HTTPException(400, "As ordens de compra precisam ser do mesmo tipo de cliente.")
        if not _same_client(base, po):
            raise HTTPException(400, "As ordens de compra precisam ser do mesmo cliente.")
    return orders


def combined_sales_memo(orders: list[dict]) -> tuple[str, float, float]:
    parts = []
    used = 0.0
    generated = 0.0
    for po in orders:
        calc = compute_odc(
            po["items"], po["dollar_rate"], po["discount_pct"], po["client_type"],
            po["hubgov_credit_pct"], po["credit_used"],
        )
        memo = build_memo(calc, po["dollar_rate"], po["discount_pct"], po["client_type"], po["credit_used"])
        parts.append(f"ODC {po['number']}\n{memo}")
        used += float(po.get("credit_used") or 0)
        generated += float(po.get("credit_generated") or 0)
    return "\n\n".join(parts), used, generated


def attach_sales_odcs(conn, order: dict) -> dict:
    ids = sales_odc_ids(order)
    numbers = []
    for odc_id in ids:
        if odc_id == int(order["purchase_order_id"]) and order.get("purchase_order_number"):
            numbers.append(order["purchase_order_number"])
            continue
        row = db.one(conn.execute("SELECT number FROM purchase_orders WHERE id=?", (odc_id,)))
        if row:
            numbers.append(row["number"])
    order["purchase_order_ids"] = ids
    order["purchase_order_numbers"] = numbers
    order["odc_label"] = " · ".join(numbers)
    return order


def sales_with_items(conn, so_id: int) -> dict | None:
    order = db.one(
        conn.execute(
            """SELECT so.*, po.number AS purchase_order_number, po.client_name, po.client_csn, po.client_document
               FROM sales_orders so JOIN purchase_orders po ON po.id = so.purchase_order_id
               WHERE so.id = ?""",
            (so_id,),
        )
    )
    if not order:
        return None
    order["items"] = db.rows(
        conn.execute("SELECT * FROM sales_order_items WHERE sales_order_id = ? ORDER BY id", (so_id,))
    )
    return attach_sales_odcs(conn, order)


def save_odc(conn, user: dict, data: dict) -> dict:
    items = data.get("items") or []
    hub = float(data.get("hubgov_credit_pct") or 0)
    if data.get("client_type") == "governo" and hub <= 0:
        hub = DEFAULT_HUBGOV_PCT
        data["hubgov_credit_pct"] = hub
    apply_credit_lines(data)
    calc = compute_odc(
        items,
        data.get("dollar_rate"),
        data.get("discount_pct"),
        data.get("client_type"),
        hub,
        data.get("credit_used"),
    )
    finalize = bool(data.get("finalize"))
    correcting = bool(data.get("correct"))
    validate_odc(data, calc, finalize or correcting, conn)
    odc_id = data.get("id")
    status = "pendente_envio" if finalize else "rascunho"
    client_id = upsert_client(conn, user["id"], data)
    terms, days = normalize_terms(data)
    prorata = flag_prorata(data)
    generated_nf = (data.get("generated_nf") or "").strip() or None
    old_rate = None

    if odc_id:
        existing = db.one(conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (odc_id,)))
        if not existing:
            raise HTTPException(404, "Ordem não encontrada.")
        if existing["status"] == "cancelado":
            raise HTTPException(400, "Esta ordem não pode mais ser alterada.")
        if existing["status"] == "enviado_pars":
            if user["role"] != "administrador" or not correcting:
                raise HTTPException(403, "Somente o administrador corrige uma ordem já enviada à PARS.")
            status = "enviado_pars"
        elif correcting:
            raise HTTPException(400, "A correção de ordem enviada só vale para pedidos já enviados à PARS.")
        if user["role"] == "vendedor" and existing["created_by"] != user["id"]:
            raise HTTPException(403, "Sem permissão.")
        old_rate = existing.get("dollar_rate")
        conn.execute(
            """UPDATE purchase_orders SET
               order_date=?, supplier_id=?, client_type=?, sale_kind=?, status=?,
               dollar_rate=?, discount_pct=?, hubgov_credit_pct=?, license_delivery=?,
               activation_date=?, payment_term_days=?, payment_terms=?, prorata=?,
               credit_used=?, credit_nf=?, credit_uses=?, generated_nf=?,
               special_condition=?, special_approved_by=?, client_id=?, client_csn=?,
               client_name=?, client_document=?, client_email=?, client_manager=?,
               client_phone=?, renewal_contracts=?, notes=?,
               list_total_usd=?, list_total_brl=?, discount_amount=?, net_total_brl=?,
               credit_generated=?, updated_at=datetime('now')
               WHERE id=?""",
            (
                data["order_date"], data["supplier_id"], data["client_type"], data["sale_kind"], status,
                data["dollar_rate"], data.get("discount_pct") or 0, hub,
                data.get("license_delivery") or "imediato", data.get("activation_date"),
                days, terms, prorata, data.get("credit_used") or 0,
                data.get("credit_nf"),
                json.dumps(data.get("credit_uses") or [], ensure_ascii=False) if data.get("credit_uses") else None,
                generated_nf, data.get("special_condition"), data.get("special_approved_by"),
                client_id, data["client_csn"].strip(), data["client_name"].strip(),
                data["client_document"].strip(), data.get("client_email"), data.get("client_manager"),
                data.get("client_phone"), data.get("renewal_contracts"), data.get("notes"),
                calc["list_total_usd"], calc["list_total_brl"], calc["discount_amount"],
                calc["net_total_brl"], calc["credit_generated"], odc_id,
            ),
        )
        conn.execute("DELETE FROM purchase_order_items WHERE purchase_order_id = ?", (odc_id,))
    else:
        seq, number = next_number(conn, "odc")
        cur = conn.execute(
            """INSERT INTO purchase_orders (
                 number, seq, order_date, supplier_id, client_type, sale_kind, status,
                 dollar_rate, discount_pct, hubgov_credit_pct, license_delivery, activation_date,
                 payment_term_days, payment_terms, prorata, credit_used, credit_nf, credit_uses, generated_nf, special_condition, special_approved_by,
                 client_id, client_csn, client_name, client_document, client_email, client_manager,
                 client_phone, renewal_contracts, notes, list_total_usd, list_total_brl,
                 discount_amount, net_total_brl, credit_generated, created_by
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                number, seq, data["order_date"], data["supplier_id"], data["client_type"],
                data["sale_kind"], status, data["dollar_rate"], data.get("discount_pct") or 0, hub,
                data.get("license_delivery") or "imediato", data.get("activation_date"),
                days, terms, prorata, data.get("credit_used") or 0,
                data.get("credit_nf"),
                json.dumps(data.get("credit_uses") or [], ensure_ascii=False) if data.get("credit_uses") else None,
                generated_nf, data.get("special_condition"), data.get("special_approved_by"),
                client_id, data["client_csn"].strip(), data["client_name"].strip(),
                data["client_document"].strip(), data.get("client_email"), data.get("client_manager"),
                data.get("client_phone"), data.get("renewal_contracts"), data.get("notes"),
                calc["list_total_usd"], calc["list_total_brl"], calc["discount_amount"],
                calc["net_total_brl"], calc["credit_generated"], user["id"],
            ),
        )
        odc_id = cur.lastrowid

    for it in items:
        qty = float(it["qty"])
        price = float(it["list_price_usd"])
        line_usd = qty * price
        line_brl = line_usd * float(data["dollar_rate"])
        raw = it.get("discount_pct") if "discount_pct" in it else None
        line_pct = None if raw is None or raw == "" else max(0.0, float(raw))
        conn.execute(
            """INSERT INTO purchase_order_items
               (purchase_order_id, product_id, product_name, sku, qty, list_price_usd, discount_pct, line_total_usd, line_total_brl)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (odc_id, it.get("product_id"), it["product_name"], it.get("sku"), qty, price, line_pct, line_usd, line_brl),
        )

    prev_gen = db.one(
        conn.execute(
            """SELECT amount, enabled, nf_number FROM hubgov_ledger
               WHERE purchase_order_id=? AND kind='generated' ORDER BY id DESC LIMIT 1""",
            (odc_id,),
        )
    )
    conn.execute("DELETE FROM hubgov_ledger WHERE purchase_order_id = ?", (odc_id,))
    post_ledger = finalize or correcting
    if post_ledger and data.get("client_type") == "governo" and calc["credit_generated"] > 0:
        nf = generated_nf or (prev_gen.get("nf_number") if prev_gen else None)
        enabled = 0
        if prev_gen and abs(float(prev_gen["amount"] or 0) - float(calc["credit_generated"])) < 0.009:
            enabled = 1 if prev_gen.get("enabled") in (1, None) else 0
        conn.execute(
            """INSERT INTO hubgov_ledger
               (client_id, purchase_order_id, kind, amount, nf_number, enabled, created_by)
               VALUES (?,?, 'generated', ?, ?, ?, ?)""",
            (client_id, odc_id, calc["credit_generated"], nf, enabled, user["id"]),
        )
    if post_ledger and float(data.get("credit_used") or 0) > 0:
        uses = data.get("credit_uses") or [{"nf": data.get("credit_nf"), "amount": data.get("credit_used") or 0}]
        for line in uses:
            if float(line.get("amount") or 0) <= 0:
                continue
            conn.execute(
                """INSERT INTO hubgov_ledger (client_id, purchase_order_id, kind, amount, nf_number, enabled, created_by)
                   VALUES (?,?, 'used', ?, ?, 1, ?)""",
                (client_id, odc_id, line.get("amount") or 0, line.get("nf"), user["id"]),
            )
    order = odc_with_items(conn, odc_id)
    sync_sales_from_odc(conn, order, old_rate)
    return order


def sync_sales_from_odc(conn, odc: dict, old_rate=None):
    """Update linked sales memo/credits. Recalc unit only when it still followed the previous ODC dollar."""
    if not odc or not odc.get("id"):
        return
    rate = float(odc.get("dollar_rate") or 0)
    prev = float(old_rate) if old_rate not in (None, "") else None
    calc = compute_odc(
        odc.get("items") or [],
        odc.get("dollar_rate"),
        odc.get("discount_pct"),
        odc.get("client_type"),
        odc.get("hubgov_credit_pct"),
        odc.get("credit_used"),
    )
    memo = build_memo(calc, odc.get("dollar_rate"), odc.get("discount_pct"), odc.get("client_type"), odc.get("credit_used"))
    sales = db.rows(
        conn.execute(
            "SELECT * FROM sales_orders WHERE purchase_order_id=? AND status!='cancelado'",
            (odc["id"],),
        )
    )
    src = {((it.get("sku") or ""), (it.get("product_name") or "")): it for it in (odc.get("items") or [])}
    for so in sales:
        extras = _extra_odc_ids(so.get("linked_odc_ids"), so["purchase_order_id"])
        if extras:
            continue
        rows = db.rows(
            conn.execute("SELECT * FROM sales_order_items WHERE sales_order_id=?", (so["id"],))
        )
        total = 0.0
        for sit in rows:
            key = ((sit.get("sku") or ""), (sit.get("product_name") or ""))
            it = src.get(key) or next(
                (x for x in (odc.get("items") or []) if (x.get("sku") or "") == (sit.get("sku") or "")),
                None,
            )
            qty = float(sit.get("qty") or 0)
            unit = float(sit.get("unit_price_brl") or 0)
            if it and prev is not None:
                catalog_old = float(it.get("list_price_usd") or 0) * prev
                if abs(unit - catalog_old) < 0.02:
                    unit = float(it.get("list_price_usd") or 0) * rate
                    conn.execute(
                        "UPDATE sales_order_items SET unit_price_brl=?, line_total_brl=? WHERE id=?",
                        (unit, unit * qty, sit["id"]),
                    )
            total += unit * qty
        conn.execute(
            """UPDATE sales_orders SET calculation_memo=?, credit_used=?, credit_generated=?,
               sale_total_brl=?, updated_at=datetime('now') WHERE id=?""",
            (memo, odc.get("credit_used") or 0, odc.get("credit_generated") or 0, total, so["id"]),
        )



def mark_sent(conn, user: dict, odc_id: int):
    order = db.one(conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (odc_id,)))
    if not order:
        raise HTTPException(404, "Ordem não encontrada.")
    if order["status"] != "pendente_envio":
        raise HTTPException(400, "Só é possível confirmar envio de ordem pendente.")
    if user["role"] == "vendedor" and order["created_by"] != user["id"]:
        raise HTTPException(403, "Sem permissão.")
    conn.execute(
        "UPDATE purchase_orders SET status='enviado_pars', sent_at=datetime('now') WHERE id=?",
        (odc_id,),
    )
    return odc_with_items(conn, odc_id)


def cancel_odc(conn, user: dict, odc_id: int):
    order = db.one(conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (odc_id,)))
    if not order:
        raise HTTPException(404, "Ordem não encontrada.")
    if order["status"] == "cancelado":
        raise HTTPException(400, "Já cancelada.")
    conn.execute("DELETE FROM hubgov_ledger WHERE purchase_order_id = ?", (odc_id,))
    conn.execute("UPDATE purchase_orders SET status='cancelado', updated_at=datetime('now') WHERE id=?", (odc_id,))
    conn.execute("UPDATE sales_orders SET status='cancelado', updated_at=datetime('now') WHERE purchase_order_id=?", (odc_id,))
    return odc_with_items(conn, odc_id)


def save_sales(conn, user: dict, data: dict) -> dict:
    raw_ids = data.get("purchase_order_ids")
    ids = []
    if isinstance(raw_ids, list):
        for item in raw_ids:
            try:
                n = int(item)
            except (TypeError, ValueError):
                continue
            if n and n not in ids:
                ids.append(n)
    if not ids and data.get("purchase_order_id"):
        ids = [int(data["purchase_order_id"])]
    if not ids:
        raise HTTPException(400, "Escolha ao menos uma ordem de compra.")
    so_id = data.get("id")
    existing = None
    if so_id:
        existing = db.one(conn.execute("SELECT * FROM sales_orders WHERE id = ?", (so_id,)))
        if not existing:
            raise HTTPException(404, "Pedido não encontrado.")
        if existing["status"] == "cancelado":
            raise HTTPException(400, "Pedido cancelado.")
        primary = int(existing["purchase_order_id"])
        if primary not in ids:
            ids.insert(0, primary)
    orders = load_sales_odcs(conn, ids)
    po = next(o for o in orders if o["id"] == (int(existing["purchase_order_id"]) if existing else orders[0]["id"]))
    extras = [o["id"] for o in orders if o["id"] != po["id"]]
    linked = json.dumps(extras) if extras else None
    items = data.get("items") or []
    if not items:
        raise HTTPException(400, "Informe os valores de venda.")
    if data.get("client_type") == "governo" and not (data.get("contract_number") or "").strip():
        raise HTTPException(400, "Informe o número do contrato administrativo.")
    if data.get("client_type") == "privado" and not (data.get("proposal_number") or "").strip():
        raise HTTPException(400, "Informe o número da proposta.")
    origin = (data.get("contact_origin") or "").strip()
    if origin not in CONTACT_ORIGINS:
        raise HTTPException(400, "Informe a origem do contato.")
    terms, days = normalize_terms(data, default_days=po.get("payment_term_days") or 30)
    if not terms:
        terms = (po.get("payment_terms") or "").strip() or (f"{days} dias" if days else "")
    prorata = flag_prorata(data)
    sale_total = sum(float(it["qty"]) * float(it["unit_price_brl"]) for it in items)
    memo, credit_used, credit_generated = combined_sales_memo(orders)
    if so_id:
        conn.execute(
            """UPDATE sales_orders SET order_date=?, client_type=?, contract_number=?, proposal_number=?,
               acceptance_date=?, margin_pct=?, seller_name=?, finance_contact_name=?, finance_contact=?,
               contact_origin=?, payment_term_days=?, payment_terms=?, prorata=?, calculation_memo=?,
               credit_used=?, credit_generated=?, sale_total_brl=?, linked_odc_ids=?, updated_at=datetime('now') WHERE id=?""",
            (
                data["order_date"], data["client_type"], data.get("contract_number"), data.get("proposal_number"),
                data.get("acceptance_date"), data.get("margin_pct") or 0, data.get("seller_name") or user["name"],
                data.get("finance_contact_name"), data.get("finance_contact"), origin,
                days, terms, prorata, memo, credit_used, credit_generated, sale_total, linked, so_id,
            ),
        )
        conn.execute("DELETE FROM sales_order_items WHERE sales_order_id = ?", (so_id,))
    else:
        seq, number = next_number(conn, "pv")
        cur = conn.execute(
            """INSERT INTO sales_orders (
                 number, seq, purchase_order_id, order_date, client_type, contract_number, proposal_number,
                 acceptance_date, margin_pct, seller_id, seller_name, finance_contact_name, finance_contact,
                 contact_origin, payment_term_days, payment_terms, prorata, calculation_memo, credit_used,
                 credit_generated, sale_total_brl, linked_odc_ids, created_by
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                number, seq, po["id"], data["order_date"], data["client_type"], data.get("contract_number"),
                data.get("proposal_number"), data.get("acceptance_date"), data.get("margin_pct") or 0,
                user["id"], data.get("seller_name") or user["name"], data.get("finance_contact_name"),
                data.get("finance_contact"), origin, days, terms, prorata, memo, credit_used,
                credit_generated, sale_total, linked, user["id"],
            ),
        )
        so_id = cur.lastrowid
    for it in items:
        qty = float(it["qty"])
        unit = float(it["unit_price_brl"])
        conn.execute(
            """INSERT INTO sales_order_items (sales_order_id, product_name, sku, qty, unit_price_brl, line_total_brl)
               VALUES (?,?,?,?,?,?)""",
            (so_id, it["product_name"], it.get("sku"), qty, unit, qty * unit),
        )
    return sales_with_items(conn, so_id)


def cancel_sales(conn, user: dict, so_id: int):
    order = db.one(conn.execute("SELECT * FROM sales_orders WHERE id = ?", (so_id,)))
    if not order:
        raise HTTPException(404, "Pedido não encontrado.")
    conn.execute("UPDATE sales_orders SET status='cancelado', updated_at=datetime('now') WHERE id=?", (so_id,))
    return sales_with_items(conn, so_id)


def credit_summary(conn) -> dict:
    gen = conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS n FROM hubgov_ledger WHERE kind='generated'"
    ).fetchone()["n"]
    pending = conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS n FROM hubgov_ledger WHERE kind='generated' AND COALESCE(enabled,1)=0"
    ).fetchone()["n"]
    available_gen = conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS n FROM hubgov_ledger WHERE kind='generated' AND COALESCE(enabled,1)=1"
    ).fetchone()["n"]
    used = conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS n FROM hubgov_ledger WHERE kind='used'"
    ).fetchone()["n"]
    return {
        "generated": gen,
        "pending": pending,
        "available": available_gen,
        "used": used,
        "remaining": available_gen - used,
    }


def available_credits(conn) -> list[dict]:
    return db.rows(
        conn.execute(
            """SELECT COALESCE(NULLIF(nf_number,''), 'Saldo inicial') AS nf,
                      SUM(CASE WHEN kind='generated' AND COALESCE(enabled,1)=1 THEN amount ELSE 0 END)
                    - SUM(CASE WHEN kind='used' THEN amount ELSE 0 END) AS remaining
               FROM hubgov_ledger
               GROUP BY COALESCE(NULLIF(nf_number,''), 'Saldo inicial')
               HAVING remaining > 0.009"""
        )
    )


def add_external_credit(conn, user: dict, nf_number: str, client_name: str, amount) -> dict:
    if user["role"] != "administrador":
        raise HTTPException(403, "Somente o administrador acrescenta crédito de outra fonte.")
    nf = (nf_number or "").strip()
    name = (client_name or "").strip()
    if not nf:
        raise HTTPException(400, "Informe a NF geradora.")
    if len(name) < 2:
        raise HTTPException(400, "Informe o cliente.")
    try:
        value = round(float(amount), 2)
    except (TypeError, ValueError):
        raise HTTPException(400, "Informe o valor do crédito.")
    if value <= 0:
        raise HTTPException(400, "O valor do crédito deve ser maior que zero.")
    found = db.one(
        conn.execute("SELECT id FROM clients WHERE lower(name)=lower(?) ORDER BY id LIMIT 1", (name,))
    )
    cur = conn.execute(
        """INSERT INTO hubgov_ledger
           (client_id, purchase_order_id, kind, amount, nf_number, notes, enabled, created_by)
           VALUES (?, NULL, 'generated', ?, ?, ?, 1, ?)""",
        (found["id"] if found else None, value, nf, name, user["id"]),
    )
    return db.one(conn.execute("SELECT * FROM hubgov_ledger WHERE id=?", (cur.lastrowid,)))


def enable_credit(conn, user: dict, ledger_id: int, nf_number: str | None) -> dict:
    if user["role"] != "administrador":
        raise HTTPException(403, "Somente o administrador habilita créditos.")
    row = db.one(conn.execute("SELECT * FROM hubgov_ledger WHERE id=?", (ledger_id,)))
    if not row:
        raise HTTPException(404, "Crédito não encontrado.")
    if row["kind"] != "generated":
        raise HTTPException(400, "Só é possível habilitar crédito gerado.")
    if int(row.get("enabled") or 0) == 1:
        raise HTTPException(400, "Este crédito já está habilitado para uso.")
    nf = (nf_number or row.get("nf_number") or "").strip()
    if not nf:
        raise HTTPException(400, "Informe o número da nota fiscal que gerou este crédito.")
    conn.execute(
        "UPDATE hubgov_ledger SET enabled=1, nf_number=? WHERE id=?",
        (nf, ledger_id),
    )
    if row.get("purchase_order_id"):
        conn.execute(
            "UPDATE purchase_orders SET generated_nf=? WHERE id=?",
            (nf, row["purchase_order_id"]),
        )
    return db.one(conn.execute("SELECT * FROM hubgov_ledger WHERE id=?", (ledger_id,)))


def correct_credit(conn, user: dict, ledger_id: int, amount, nf_number: str | None = None) -> dict:
    if user["role"] != "administrador":
        raise HTTPException(403, "Somente o administrador corrige créditos.")
    row = db.one(conn.execute("SELECT * FROM hubgov_ledger WHERE id=?", (ledger_id,)))
    if not row:
        raise HTTPException(404, "Crédito não encontrado.")
    if row["kind"] != "generated":
        raise HTTPException(400, "Só é possível corrigir crédito gerado.")
    try:
        new_amt = float(amount)
    except (TypeError, ValueError):
        raise HTTPException(400, "Informe um valor válido.")
    if new_amt <= 0:
        raise HTTPException(400, "O crédito gerado deve ser maior que zero.")
    enabled = int(row.get("enabled") if row.get("enabled") is not None else 1)
    if enabled == 1:
        summary = credit_summary(conn)
        delta = new_amt - float(row["amount"] or 0)
        if summary["remaining"] + delta < -0.009:
            raise HTTPException(400, "A correção deixaria o saldo disponível negativo.")
    nf = (nf_number or "").strip() or row.get("nf_number")
    note = (row.get("notes") or "").strip()
    extra = f"Corrigido de R$ {float(row['amount'] or 0):.2f} para R$ {new_amt:.2f}."
    notes = (note + " " + extra).strip()
    conn.execute(
        "UPDATE hubgov_ledger SET amount=?, nf_number=?, notes=? WHERE id=?",
        (new_amt, nf, notes, ledger_id),
    )
    if row.get("purchase_order_id"):
        conn.execute(
            "UPDATE purchase_orders SET credit_generated=?, generated_nf=COALESCE(?, generated_nf) WHERE id=?",
            (new_amt, nf, row["purchase_order_id"]),
        )
    return db.one(conn.execute("SELECT * FROM hubgov_ledger WHERE id=?", (ledger_id,)))

