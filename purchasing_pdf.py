#!/usr/bin/env python3
"""purchasing_pdf.py -- the order PDF made on Confirm order (purchasing_quotes_spec.md
section 6). Saved as data/orders/order_<id>_<yyyymmdd>.pdf under the project.
The file holds the vendor's account details: data/ is kept out of git."""
import datetime
import os
from decimal import Decimal
from xml.sax.saxutils import escape

import albert_runtime
import purchasing_store as ps

OUT_DIR = str(albert_runtime.data_root() / "data" / "orders")


def _money(v, cur=""):
    if v is None:
        return "—"
    return f"{v:,.2f} {cur}".strip()


def totals(quote):
    """(total in quote currency, total in PHP, how it was worked out) -- price × qty
    offered (1 if not given) + shipping. PHP total only when price_php is known."""
    if not quote or quote.get("price") is None:
        return None, None, ""
    qty = quote.get("qty_offered") or 1
    ship = quote.get("shipping_cost") or Decimal("0")
    total = quote["price"] * qty + ship
    how = f"{qty} × {quote['price']:,.2f}" + (f" + {ship:,.2f} shipping" if ship else "")
    php = None
    if quote.get("price_php") is not None:
        rate = quote["price_php"] / quote["price"] if quote["price"] else None
        php = quote["price_php"] * qty + (ship * rate if rate and ship else Decimal("0"))
    return total, php, how


def build(order, vendor, vendor_contacts, quote, method, out_dir=None):
    """Write the PDF and return its path."""
    out_dir = out_dir or OUT_DIR
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"order_{order['order_id']}_{datetime.date.today():%Y%m%d}.pdf")
    st = getSampleStyleSheet()
    body = st["BodyText"]

    def table(rows):
        t = Table([[Paragraph(f"<b>{k}</b>", body), Paragraph(escape(str(v if v not in (None, "") else "—")), body)]
                   for k, v in rows], colWidths=[45 * mm, 125 * mm])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#dddddd"))]))
        return t

    cur = (quote or {}).get("currency") or ""
    total, total_php, how = totals(quote)
    when = order.get("confirmed_at") or datetime.datetime.now().astimezone()
    verified = method.get("verified_at") if method else None
    address = ", ".join(x for x in (vendor.get("address_line1"), vendor.get("address_line2"), vendor.get("barangay"),
                                    vendor.get("city"), vendor.get("province"), vendor.get("postal_code"),
                                    vendor.get("country")) if x)
    story = [
        Paragraph(f"Purchase order #{order['order_id']}", st["Title"]),
        Paragraph(f"Date: {when:%B} {when.day}, {when:%Y} &nbsp; Status: {ps.STATUS_LABEL.get(order['status'], order['status'])}",
                  body),
        Spacer(1, 6 * mm), Paragraph("Item", st["Heading2"]),
        table([("Item", order.get("item_name")), ("Strength / size", order.get("strength_size")),
               ("Form", order.get("form")), ("Quantity", order.get("quantity")),
               ("Deliver to", order.get("delivery_address") or ps.default_delivery())]),
        Spacer(1, 6 * mm), Paragraph("Vendor", st["Heading2"]),
        table([("Name", vendor.get("name")), ("Type", vendor.get("vendor_type")),
               ("Phone", vendor.get("phone")), ("Contact person", vendor.get("contact_person")),
               ("Address", address), ("Landmark", vendor.get("landmark"))]
              + [(c["channel"].capitalize(), c["value"]) for c in vendor_contacts]),
        Spacer(1, 6 * mm), Paragraph("Quote", st["Heading2"]),
        table([("Price", _money((quote or {}).get("price"), cur) + (f" per {quote['unit']}" if quote and quote.get("unit") else "")),
               ("Price (PHP)", _money((quote or {}).get("price_php"), "PHP")),
               ("Qty offered / MOQ", f"{(quote or {}).get('qty_offered') or '—'} / {(quote or {}).get('moq') or '—'}"),
               ("Shipping", _money((quote or {}).get("shipping_cost"), cur)
                + (f" ({quote['shipping_method']})" if quote and quote.get("shipping_method") else "")),
               ("Lead time", f"{quote['lead_time_days']} days" if quote and quote.get("lead_time_days") else None),
               ("Total", (_money(total, cur) + (f" ({how})" if how else "")) if total is not None else None),
               ("Total (PHP)", _money(total_php, "PHP") if total_php is not None else None)]),
        Spacer(1, 6 * mm), Paragraph("Payment method (verified)", st["Heading2"]),
        table([("Method", (method or {}).get("method")), ("Account name", (method or {}).get("account_name")),
               ("Account no.", (method or {}).get("account_no")), ("Bank", (method or {}).get("bank_name")),
               ("Branch", (method or {}).get("branch")), ("SWIFT", (method or {}).get("swift")),
               ("IFSC", (method or {}).get("ifsc")),
               ("Verified", f"{verified:%b} {verified.day}, {verified:%Y}" if verified else None)]),
    ]
    if order.get("notes"):
        story += [Spacer(1, 6 * mm), Paragraph("Notes", st["Heading2"]),
                  Paragraph(escape(order["notes"]).replace("\n", "<br/>"), body)]
    SimpleDocTemplate(path, pagesize=A4, title=f"Order #{order['order_id']}",
                      leftMargin=20 * mm, rightMargin=20 * mm, topMargin=18 * mm, bottomMargin=18 * mm).build(story)
    return path
