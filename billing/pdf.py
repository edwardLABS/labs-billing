"""Billing's own printable invoice (Ed, 2026-12-03).

QuickBooks always copies the customer's shipping address onto invoices made through its API and prints it as
"Ship to", and the API cannot turn that off. So Accounting prints / downloads the invoice from billing instead:
the same QuickBooks invoice (read live), drawn without Ship to.
"""
import datetime
import io
from pathlib import Path

LOGO = Path(__file__).parent / "static" / "logo.png"


def _money(cents, currency):
    sign = "-" if cents < 0 else ""
    text = f"{abs(cents) / 100:,.2f}"
    return f"{sign}{'S$' if currency == 'SGD' else '$'}{text}"


def _date(iso):
    if not iso:
        return ""
    try:
        return datetime.date.fromisoformat(iso).strftime("%m/%d/%Y")
    except ValueError:
        return iso


def render(data):
    """data: qbo.print_data(...). Returns PDF bytes."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    cur = data.get("currency") or "USD"
    base = ParagraphStyle("b", fontName="Helvetica", fontSize=9, leading=11.5)
    small = ParagraphStyle("s", parent=base, fontSize=8, leading=10)
    bold = ParagraphStyle("bd", parent=base, fontName="Helvetica-Bold")
    right = ParagraphStyle("r", parent=base, alignment=TA_RIGHT)
    title = ParagraphStyle("t", parent=base, fontName="Helvetica-Bold", fontSize=20, leading=24,
                           textColor=colors.HexColor("#1f4e79"))
    label = ParagraphStyle("l", parent=small, fontName="Helvetica-Bold", textColor=colors.HexColor("#555555"))

    def p(text, style=base):
        return Paragraph(escape(str(text or "")).replace("\n", "<br/>"), style)

    def lines(items, style=base):
        return Paragraph("<br/>".join(escape(str(x)) for x in items if x), style)

    co = data["company"]
    head_left = [p("INVOICE", title), Spacer(1, 4), p(co.get("name"), bold),
                 lines(co.get("address") or []), lines([co.get("email"), co.get("phone")])]
    logo = Image(str(LOGO), width=1.6 * inch, height=1.6 * inch * 167 / 320) if LOGO.exists() else ""
    header = Table([[head_left, logo]], colWidths=[5.2 * inch, 2.3 * inch])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    cust = data["customer"]
    bill = [cust.get("name")]
    if cust.get("company_name") and cust["company_name"] != cust.get("name"):
        bill.append(cust["company_name"])
    bill += cust.get("bill_to") or []
    details = [("Invoice no.", data.get("doc_number")), ("Invoice date", _date(data.get("txn_date"))),
               ("Terms", data.get("terms")), ("Due date", _date(data.get("due_date")))]
    details += [(f["name"], f["value"]) for f in data.get("fields") or []]
    det = Table([[p(k, label), p(v)] for k, v in details if v], colWidths=[1.25 * inch, 2.25 * inch])
    det.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 1),
                             ("BOTTOMPADDING", (0, 0), (-1, -1), 1), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    bill_box = [p("Bill to", label), Spacer(1, 2), lines(bill)]
    parties = Table([[bill_box, det]], colWidths=[4.0 * inch, 3.5 * inch])
    parties.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                 ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eef3f8")),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 8),
                                 ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))

    show_dates = any(l.get("service_date") for l in data["lines"])
    head = (["Date"] if show_dates else []) + ["Product or service", "Description", "Qty", "Rate", "Amount"]
    rows = [[p(h, label) for h in head]]
    for l in data["lines"]:
        qty = l.get("qty")
        qty_text = "" if qty is None else (f"{qty:g}" if isinstance(qty, (int, float)) else str(qty))
        rate = "" if l.get("rate_cents") is None else _money(l["rate_cents"], cur)
        row = ([p(_date(l.get("service_date")), small)] if show_dates else []) + [
            p(l.get("item"), small), p(l.get("description"), small), p(qty_text, ParagraphStyle("q", parent=small, alignment=TA_RIGHT)),
            p(rate, ParagraphStyle("rr", parent=small, alignment=TA_RIGHT)),
            p(_money(l["amount_cents"], cur), ParagraphStyle("ra", parent=small, alignment=TA_RIGHT))]
        rows.append(row)
    widths = ([0.8 * inch] if show_dates else []) + [1.4 * inch, (3.0 if show_dates else 3.8) * inch,
                                                       0.45 * inch, 0.9 * inch, 0.95 * inch]
    table = Table(rows, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.HexColor("#1f4e79")),
                               ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.HexColor("#dddddd")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 3),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))

    subtotal = sum(l["amount_cents"] for l in data["lines"])
    sums = [("Subtotal", subtotal)]
    if data.get("discount_cents"):
        sums.append(("Discount", -data["discount_cents"]))
    if data.get("tax_cents"):
        sums.append(("Tax", data["tax_cents"]))
    sums.append(("Total", data["total_cents"]))
    paid = data["total_cents"] - data.get("balance_cents", data["total_cents"])
    if paid:
        sums.append(("Payments", -paid))
    sums.append((f"Balance due ({cur})", data.get("balance_cents", data["total_cents"])))
    tot = Table([[p(k, right if k != sums[-1][0] else ParagraphStyle("bk", parent=bold, alignment=TA_RIGHT)),
                  p(_money(v, cur), right if k != sums[-1][0] else ParagraphStyle("bv", parent=bold, alignment=TA_RIGHT))]
                 for k, v in sums], colWidths=[1.6 * inch, 1.1 * inch], hAlign="RIGHT")
    tot.setStyle(TableStyle([("LINEABOVE", (0, -1), (-1, -1), 0.8, colors.HexColor("#1f4e79")),
                             ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch,
                            topMargin=0.5 * inch, bottomMargin=0.6 * inch,
                            title=f"Invoice {data.get('doc_number') or ''}".strip(), author=co.get("name") or "")

    def footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawRightString(letter[0] - 0.5 * inch, 0.35 * inch, f"Page {doc_.page}")
        canvas.restoreState()

    doc.build([header, Spacer(1, 14), parties, Spacer(1, 14), table, Spacer(1, 10), tot],
              onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
