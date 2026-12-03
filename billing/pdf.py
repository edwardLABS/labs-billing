"""Billing's own printable invoice (Ed, 2026-12-03).

QuickBooks always copies the customer's shipping address onto invoices made through its API and prints it as
"Ship to", and the API cannot turn that off. So Accounting prints / downloads the invoice from billing instead:
the same QuickBooks invoice (read live), drawn without Ship to, in the layout of Ed's sample (invoice 80972).
"""
import datetime
import io


def _amount(cents):
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) / 100:,.2f}"


def _money(cents, currency):
    sign = "-" if cents < 0 else ""
    return f"{sign}{'S$' if currency == 'SGD' else '$'}{abs(cents) / 100:,.2f}"


def fmt_date(iso):
    """'2026-11-25' -> '25 Nov 2026' (Ed's date format for the whole app)."""
    if not iso:
        return ""
    try:
        d = datetime.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return str(iso)
    return f"{d.day:02d} {d.strftime('%b')} {d.year}"


def _AtBottom(inner):
    """A flowable that sits at the bottom of the page it lands on (moves to a new page if it doesn't fit)."""
    from reportlab.platypus import Flowable

    class AtBottom(Flowable):
        def wrap(self, aw, ah):
            self.iw, self.ih = inner.wrap(aw, ah)
            self.height = max(self.ih, ah - 1) if self.ih <= ah else self.ih
            return aw, self.height

        def draw(self):
            inner.drawOn(self.canv, 0, 0)

    return AtBottom()


def render(data):
    """data: qbo.print_data(...). Returns PDF bytes."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    cur = data.get("currency") or "USD"
    width = letter[0] - 1.5 * inch
    base = ParagraphStyle("b", fontName="Helvetica", fontSize=9.5, leading=12.5)
    bold = ParagraphStyle("bd", parent=base, fontName="Helvetica-Bold")
    label = ParagraphStyle("l", parent=base, fontName="Helvetica-Bold", fontSize=8.5, leading=11)
    label_r = ParagraphStyle("lr", parent=label, alignment=TA_RIGHT)
    right = ParagraphStyle("r", parent=base, alignment=TA_RIGHT)
    title = ParagraphStyle("t", parent=base, fontSize=22, leading=26, textColor=colors.HexColor("#222222"))
    head = ParagraphStyle("h", parent=base, fontSize=8.5, leading=11)
    head_r = ParagraphStyle("hr", parent=head, alignment=TA_RIGHT)
    small = ParagraphStyle("s", parent=base, fontSize=8.5, leading=11)
    due_l = ParagraphStyle("dl", parent=base, alignment=TA_CENTER)
    due_v = ParagraphStyle("dv", parent=base, fontName="Helvetica-Bold", fontSize=16, leading=20, alignment=TA_RIGHT)
    pad0 = [("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ("VALIGN", (0, 0), (-1, -1), "TOP")]

    def p(text, style=base):
        return Paragraph(escape(str(text or "")).replace("\n", "<br/>"), style)

    def lines(items, style=base):
        return Paragraph("<br/>".join(escape(str(x)) for x in items if x), style)

    co = data["company"]
    company = [p(co.get("name"), bold), lines((co.get("address") or []) + [co.get("email"), co.get("phone")])]

    cust = data["customer"]
    bill = [cust.get("name")]
    if cust.get("company_name") and cust["company_name"] != cust.get("name"):
        bill.append(cust["company_name"])
    bill += cust.get("bill_to") or []
    # Ed's sample layout, plus terms and due date (Ed, 2026-12-03).
    meta = [("INVOICE #", data.get("doc_number")), ("DATE", fmt_date(data.get("txn_date"))),
            ("DUE DATE", fmt_date(data.get("due_date"))), ("TERMS", data.get("terms"))]
    meta_t = Table([[p(k, label_r), p(v)] for k, v in meta if v], colWidths=[1.1 * inch, 1.5 * inch])
    meta_t.setStyle(TableStyle(pad0 + [("LEFTPADDING", (1, 0), (1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    parties = Table([[[p("BILL TO", label), Spacer(1, 2), lines(bill)], meta_t]],
                    colWidths=[width - 2.6 * inch, 2.6 * inch])
    parties.setStyle(TableStyle(pad0))

    flow = [*company, Spacer(1, 18), p("INVOICE", title), Spacer(1, 10), parties, Spacer(1, 10)]

    rule = Table([[""]], colWidths=[width])
    rule.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, 0), 0.8, colors.HexColor("#222222"))]))
    flow += [Spacer(1, 6), rule]
    fields = [f for f in data.get("fields") or [] if f.get("value")]
    if fields:
        cells = [[p(str(f["name"]).upper(), label), Spacer(1, 2), p(f["value"])] for f in fields]
        ft = Table([cells], colWidths=[width / max(len(cells), 3)] * len(cells), hAlign="LEFT")
        ft.setStyle(TableStyle(pad0 + [("RIGHTPADDING", (0, 0), (-1, -1), 12)]))
        flow += [ft, Spacer(1, 14)]

    rows = [[p("DATE", head), p("DESCRIPTION", head), p("AMOUNT", head_r)]]
    for l in data["lines"]:
        rows.append([p(fmt_date(l.get("service_date"))), p(l.get("description") or l.get("item")),
                     p(_amount(l["amount_cents"]), right)])
    table = Table(rows, colWidths=[1.1 * inch, width - 2.2 * inch, 1.1 * inch], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d4d4d4")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                               ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
    flow += [table, Spacer(1, 8)]

    subtotal = sum(l["amount_cents"] for l in data["lines"])
    balance = data.get("balance_cents", data["total_cents"])
    extra = []
    if data.get("discount_cents") or data.get("tax_cents") or balance != data["total_cents"]:
        extra.append(("SUBTOTAL", subtotal))
        if data.get("discount_cents"):
            extra.append(("DISCOUNT", -data["discount_cents"]))
        if data.get("tax_cents"):
            extra.append(("TAX", data["tax_cents"]))
        extra.append(("TOTAL", data["total_cents"]))
        if balance != data["total_cents"]:
            extra.append(("PAYMENTS", balance - data["total_cents"]))
    if extra:
        et = Table([[p(k, label_r), p(_amount(v), right)] for k, v in extra],
                   colWidths=[1.6 * inch, 1.1 * inch], hAlign="RIGHT")
        et.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
        flow += [et, Spacer(1, 4)]

    due_label = "BALANCE DUE" + (f" ({cur})" if cur != "USD" else "")
    memo = data.get("memo") or ""
    due = Table([[p(memo, small), p(due_label, due_l), p(_money(balance, cur), due_v)]],
                colWidths=[width - 4.2 * inch, 1.8 * inch, 2.4 * inch])
    due.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, 0), 0.8, colors.HexColor("#999999"), 1, (1, 2)),
                             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 10),
                             ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 6)]))
    flow.append(due)

    pay = (data.get("payment_info") or "").strip()
    bank = data.get("bank") or []
    if bank or pay:   # the company's default bank account, set by an Admin on Admin -> QuickBooks
        # Ed, 2026-12-03: small, at the bottom left of the (last) page.
        tiny = ParagraphStyle("tn", parent=base, fontSize=7, leading=8.6)
        tiny_l = ParagraphStyle("tl", parent=tiny, fontName="Helvetica-Bold")
        box_w = 3.6 * inch
        if bank:
            inner = Table([[p(k.upper(), tiny_l), p(v, tiny)] for k, v in bank], colWidths=[1.05 * inch, box_w - 1.25 * inch])
            inner.setStyle(TableStyle(pad0 + [("BOTTOMPADDING", (0, 0), (-1, -1), 0.5)]))
        else:
            inner = p(pay, tiny)
        box = Table([[[p("PAYMENT DETAILS", tiny_l), Spacer(1, 2), inner]]], colWidths=[box_w], hAlign="LEFT")
        box.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                                 ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
        flow += [Spacer(1, 12), _AtBottom(box)]

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=letter, leftMargin=0.75 * inch, rightMargin=0.75 * inch,
                            topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                            title=f"Invoice {data.get('doc_number') or ''}".strip(), author=co.get("name") or "")

    def footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawRightString(letter[0] - 0.75 * inch, 0.35 * inch, f"Page {doc_.page}")
        canvas.restoreState()

    doc.build(flow, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
