"""Excel (openpyxl) and PDF (WeasyPrint) exports built from the ledger reports.

No money logic lives here: every figure comes from ``ledger.month_report`` / ``quarter_report`` /
``year_report`` / ``payroll_details``.  Money is written to Excel as baht (satang / 100) with ``#,##0.00``.
"""
from __future__ import annotations

import datetime as dt
import io
import logging
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.formatting import THAI_MONTHS_ABBR, THAI_MONTHS_FULL, thaidate
from app.models import AccountTxn, BankTxn, TxnClass
from app.services import ledger
from app.web import STATIC_DIR, templates

log = logging.getLogger(__name__)

MONEY_FMT = "#,##0.00"
HEAD_FILL = PatternFill("solid", fgColor="1F5FA8")
HEAD_FONT = Font(bold=True, color="FFFFFF")
TOTAL_FILL = PatternFill("solid", fgColor="E7F0FA")
FONT_DIR = STATIC_DIR / "fonts"

CLASS_TH = {
    TxnClass.maemanee: "แม่มณี", TxnClass.customer_transfer: "ลูกค้าโอน", TxnClass.internal: "โอนภายใน",
    TxnClass.expense: "รายจ่าย", TxnClass.payroll: "เงินเดือน", TxnClass.advance_dividend: "เบิกปันผล",
    TxnClass.refund: "คืนเงินลูกค้า", TxnClass.ignored: "ลบออก (ไม่นับ)",
    TxnClass.unclassified: "ยังไม่จัดหมวด",
}
STATUS_TH = {"ok": "ปกติ", "pending_statement": "รอ statement", "missing_total": "ยังไม่คีย์"}
KIND_TH = {"salary": "เงินเดือน", "surgery": "ผ่าตัด", "us": "Ultrasound", "ot": "OT/ลา", "pt": "Part-time"}


# ---------------------------------------------------------------------------- names / paths
def month_filename(year_be: int, month: int, ext: str) -> str:
    return f"saimoon-{year_be}-{month:02d}.{ext}"


def quarter_filename(year_be: int, q: int, ext: str) -> str:
    return f"saimoon-{year_be}-q{q}.{ext}"


def year_filename(year_be: int, ext: str) -> str:
    return f"saimoon-{year_be}.{ext}"


def exports_dir(data_dir: Path, year_be: int) -> Path:
    return Path(data_dir) / "exports" / str(year_be)


def pdf_available() -> bool:
    try:
        import weasyprint  # noqa: F401
    except Exception:  # ImportError or OSError (missing pango/gobject libraries)
        return False
    return True


# ---------------------------------------------------------------------------- xlsx helpers
def _baht(satang: int | None):
    return None if satang is None else satang / 100


def _header(ws, row: int, labels: list[str]) -> None:
    for i, label in enumerate(labels, 1):
        c = ws.cell(row=row, column=i, value=label)
        c.fill, c.font = HEAD_FILL, HEAD_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _put(ws, row: int, values: list, money_cols: set[int] = frozenset(), bold: bool = False, fill=None) -> None:
    """Write one row; ``values`` entries at 1-based ``money_cols`` are satang ints -> baht cells."""
    for i, v in enumerate(values, 1):
        c = ws.cell(row=row, column=i, value=_baht(v) if i in money_cols else v)
        if i in money_cols:
            c.number_format = MONEY_FMT
            c.alignment = Alignment(horizontal="right")
        if bold:
            c.font = Font(bold=True)
        if fill is not None:
            c.fill = fill


def _widths(ws, minimum: int = 10, maximum: int = 48) -> None:
    widths: dict[int, int] = {}
    for row in ws.iter_rows():
        for c in row:
            if c.value is None:
                continue
            text = f"{c.value:,.2f}" if isinstance(c.value, float) else str(c.value)
            widths[c.column] = max(widths.get(c.column, 0), len(text))
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = max(minimum, min(maximum, w + 3))


def _title(ws, text: str, sub: str | None = None) -> int:
    ws["A1"] = text
    ws["A1"].font = Font(bold=True, size=14)
    if sub:
        ws["A2"] = sub
        ws["A2"].font = Font(color="6B7A75")
    return 4


def _to_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------- month workbook
def month_xlsx(db: Session, rep: ledger.MonthReport) -> bytes:
    wb = Workbook()
    label = f"{THAI_MONTHS_FULL[rep.month - 1]} {rep.year_be}"
    _sheet_summary(wb.active, rep, label)
    _sheet_daily(wb.create_sheet("รายวัน"), rep, label)
    _sheet_expenses(wb.create_sheet("รายจ่าย"), db, rep, label)
    _sheet_ot_pt(wb.create_sheet("OT-PT"), rep, label)
    _sheet_payroll(wb.create_sheet("Payroll"), rep, label)
    _sheet_statement(wb.create_sheet("Statement"), db, rep, label)
    return _to_bytes(wb)


def _sheet_summary(ws, rep: ledger.MonthReport, label: str) -> None:
    ws.title = "สรุป"
    r = _title(ws, f"สรุปเดือน {label}", "ทรายมูลสัตวแพทย์")
    lines = [
        ("รายได้รวม (ยอดที่คีย์)", rep.income), ("— รักษา", rep.treatment_total),
        ("— ผ่าตัด", rep.surgery_total), ("— Ultrasound", rep.us_total),
        ("ส่วนของร้านจากค่าผ่าตัด (รวมในรายได้แล้ว)", rep.shop_surgery_share),
        ("คืนเงินลูกค้า", rep.refunds), ("รายจ่ายทั่วไป", rep.expenses_total),
        ("Payroll", rep.payroll.total), ("กำไรสุทธิ", rep.profit.profit), ("Diff กระทบยอดรวมเดือน", rep.recon_diff),
    ]
    for name, v in lines:
        bold = name in ("กำไรสุทธิ", "รายได้รวม (ยอดที่คีย์)")
        _put(ws, r, [name, v], {2}, bold=bold)
        r += 1
    _put(ws, r, ["วันที่รอ statement", rep.pending_days])
    r += 2
    ws.cell(row=r, column=1, value="รายจ่ายตามหมวด").font = Font(bold=True)
    r += 1
    for k, v in rep.expenses_by_category.items():
        _put(ws, r, [k, v], {2})
        r += 1
    r += 1
    ws.cell(row=r, column=1, value="ยอดคงเหลือบัญชี").font = Font(bold=True)
    r += 1
    _header(ws, r, ["บัญชี", "ยกมา", "เข้า", "ออก", "คงเหลือ", "Statement", "ปรับยอด"])
    r += 1
    for b in rep.balances:
        _put(ws, r, [b.name, b.opening, b.inflow, b.outflow, b.closing, b.statement_closing, b.adjustments], {2, 3, 4, 5, 6, 7})
        r += 1
    if rep.warnings:
        r += 1
        ws.cell(row=r, column=1, value="คำเตือน").font = Font(bold=True)
        for w in rep.warnings:
            r += 1
            ws.cell(row=r, column=1, value=w)
    _widths(ws)
    ws.column_dimensions["A"].width = 44


def _sheet_daily(ws, rep: ledger.MonthReport, label: str) -> None:
    r = _title(ws, f"รายวัน {label}")
    docs = sorted(rep.surgery_by_doctor, key=lambda pid: rep.names.get(pid, ""))
    heads = (["วันที่", "ยอดรวมที่คีย์"] + [f"ผ่าตัด {rep.names.get(p, p)}" for p in docs]
             + ["ผ่าตัดรวม", "Ultrasound", "รักษา", "Loyverse เงินสด", "แม่มณี", "ลูกค้าโอน", "คืนเงิน", "Diff", "สถานะ", "หมายเหตุ"])
    _header(ws, r, heads)
    ws.freeze_panes = ws.cell(row=r + 1, column=2)
    money = set(range(2, 2 + len(docs) + 9))
    money.discard(len(heads) - 1)  # status column
    first = r + 1
    for d in rep.days:
        r += 1
        vals = ([thaidate(d.date), d.keyed] + [d.surgery_by_doctor.get(p, 0) for p in docs]
                + [d.surgery_total, d.us, d.treatment, d.loyverse, d.maemanee, d.transfers, d.refunds, d.diff,
                   STATUS_TH.get(d.status, d.status), d.note or ""])
        _put(ws, r, vals, money)
    r += 1
    totals = (["รวม", rep.income] + [rep.surgery_by_doctor.get(p, 0) for p in docs]
              + [rep.surgery_total, rep.us_total, rep.treatment_total,
                 sum(d.loyverse for d in rep.days), sum(d.maemanee or 0 for d in rep.days),
                 sum(d.transfers for d in rep.days), rep.refunds, rep.recon_diff, "", ""])
    _put(ws, r, totals, money, bold=True, fill=TOTAL_FILL)
    ws.auto_filter.ref = f"A{first - 1}:{get_column_letter(len(heads))}{r - 1}"
    _widths(ws)


def _sheet_expenses(ws, db: Session, rep: ledger.MonthReport, label: str) -> None:
    r = _title(ws, f"รายจ่าย {label}")
    first, last = ledger.month_range(rep.year_ad, rep.month)
    rows: list[tuple] = []
    for b in db.scalars(select(BankTxn).where(BankTxn.attributed_date.between(first, last),
                                              BankTxn.txn_class == TxnClass.expense)
                        .order_by(BankTxn.attributed_date, BankTxn.id)):
        rows.append((b.attributed_date, "Statement", b.category or ledger.UNCATEGORIZED,
                     b.description or "", b.note or "", -b.amount_satang))
    for t in db.scalars(select(AccountTxn).where(AccountTxn.date.between(first, last),
                                                 AccountTxn.txn_class == TxnClass.expense)
                        .order_by(AccountTxn.date, AccountTxn.id)):
        rows.append((t.date, "คีย์เอง", t.category or ledger.UNCATEGORIZED, "", t.note or "", -t.amount_satang))
    rows.sort(key=lambda x: x[0])
    _header(ws, r, ["วันที่", "ที่มา", "หมวด", "รายละเอียด", "หมายเหตุ", "จำนวน"])
    ws.freeze_panes = ws.cell(row=r + 1, column=1)
    for d, src, cat, desc, note, amt in rows:
        r += 1
        _put(ws, r, [thaidate(d), src, cat, desc, note, amt], {6})
    r += 1
    _put(ws, r, ["รวม", "", "", "", "", rep.expenses_total], {6}, bold=True, fill=TOTAL_FILL)
    r += 2
    ws.cell(row=r, column=1, value="สรุปตามหมวด").font = Font(bold=True)
    for k, v in rep.expenses_by_category.items():
        r += 1
        _put(ws, r, [k, "", "", "", "", v], {6})
    _widths(ws)


def _sheet_ot_pt(ws, rep: ledger.MonthReport, label: str) -> None:
    r = _title(ws, f"OT / ลา / Part-time {label}")
    _header(ws, r, ["ประเภท", "วันที่", "ชื่อ", "จำนวน", "หมายเหตุ"])
    ws.freeze_panes = ws.cell(row=r + 1, column=1)
    pt_label = ledger.pt_labels(rep.pt_entries)
    for e in rep.ot_entries:
        r += 1
        _put(ws, r, ["OT" if e.amount_satang >= 0 else "ลา/หัก", thaidate(e.date), rep.names.get(e.person_id, "?"),
                     e.amount_satang, e.note or ""], {4})
    for e in rep.pt_entries:
        r += 1
        _put(ws, r, ["PT", thaidate(e.date), pt_label[e.id], e.amount_satang, e.note or ""], {4})
    r += 1
    _put(ws, r, ["รวม", "", "", sum(e.amount_satang for e in rep.ot_entries) + sum(e.amount_satang for e in rep.pt_entries), ""],
         {4}, bold=True, fill=TOTAL_FILL)
    _widths(ws)


def _sheet_payroll(ws, rep: ledger.MonthReport, label: str) -> None:
    r = _title(ws, f"Payroll {label}")
    _header(ws, r, ["ชื่อ", "เงินเดือน", "ผ่าตัด", "Ultrasound", "OT/ลา", "Part-time", "รวม"])
    ws.freeze_panes = ws.cell(row=r + 1, column=2)
    for ln in rep.payroll.lines:
        r += 1
        _put(ws, r, [ln.name, ln.salary, ln.surgery_share, ln.us_share, ln.ot_total, ln.pt_total, ln.total],
             {2, 3, 4, 5, 6, 7})
    pl = rep.payroll.lines
    r += 1
    _put(ws, r, ["รวม", sum(x.salary for x in pl), sum(x.surgery_share for x in pl), sum(x.us_share for x in pl),
                 sum(x.ot_total for x in pl), sum(x.pt_total for x in pl), rep.payroll.total],
         {2, 3, 4, 5, 6, 7}, bold=True, fill=TOTAL_FILL)
    r += 2
    ws.cell(row=r, column=1, value="รายละเอียด").font = Font(bold=True)
    r += 1
    _header(ws, r, ["ชื่อ", "วันที่", "ประเภท", "รายการ", "จำนวน"])
    details = ledger.payroll_details(rep)
    for ln in rep.payroll.lines:
        for d in details.get(ln.key, []):
            r += 1
            _put(ws, r, [ln.name, thaidate(d.date) if d.date else "", KIND_TH.get(d.kind, d.kind), d.label, d.amount],
                 {5})
    _widths(ws)


def _sheet_statement(ws, db: Session, rep: ledger.MonthReport, label: str) -> None:
    r = _title(ws, f"Statement {label}")
    first, last = ledger.month_range(rep.year_ad, rep.month)
    _header(ws, r, ["วันเวลา", "รหัส", "ช่องทาง", "รายละเอียด", "หมายเหตุ", "จำนวน", "คงเหลือ", "ประเภท", "หมวด", "วันที่บันทึก"])
    ws.freeze_panes = ws.cell(row=r + 1, column=1)
    rows = db.scalars(select(BankTxn).where(
        BankTxn.posted_at >= dt.datetime.combine(first, dt.time.min),
        BankTxn.posted_at < dt.datetime.combine(last + dt.timedelta(days=1), dt.time.min),
    ).order_by(BankTxn.posted_at, BankTxn.id))
    for b in rows:
        r += 1
        _put(ws, r, [f"{thaidate(b.posted_at)} {b.posted_at:%H:%M}", b.code or "", b.channel or "",
                     b.description or "", b.note or "", b.amount_satang, b.balance_satang,
                     CLASS_TH.get(b.txn_class, b.txn_class.value), b.category or "", thaidate(b.attributed_date)],
             {6, 7})
    _widths(ws)


# ---------------------------------------------------------------------------- quarter / year workbooks
def _quarter_sheet(ws, qr: ledger.QuarterReport, title: str) -> None:
    r = _title(ws, title)
    _header(ws, r, ["เดือน", "กำไร"])
    for m, p in qr.months:
        r += 1
        _put(ws, r, [THAI_MONTHS_FULL[m - 1], p], {2})
    r += 1
    _put(ws, r, ["รวมไตรมาส", qr.profit], {2}, bold=True, fill=TOTAL_FILL)
    if qr.dividends:
        r += 1
        _put(ws, r, ["กองปันผล (ไม่นำขาดทุนมาหัก)", qr.dividends.pool], {2})
        r += 2
        _header(ws, r, ["หุ้นส่วน", "%", "ส่วนแบ่ง", "เบิกล่วงหน้า", "คงจ่าย", "หมายเหตุ"])
        for ln in qr.dividends.lines:
            r += 1
            _put(ws, r, [qr.names.get(ln.person, str(ln.person)), ln.bp / 100, ln.share, ln.advance, ln.payable,
                         "เบิกเกิน" if ln.overdrawn else ""], {3, 4, 5})
            ws.cell(row=r, column=2).number_format = "0.##"
    r += 2
    ws.cell(row=r, column=1, value="รายการเบิกล่วงหน้า").font = Font(bold=True)
    r += 1
    _header(ws, r, ["วันที่", "หุ้นส่วน", "จำนวน", "ที่มา", "หมายเหตุ"])
    for a in qr.advances:
        r += 1
        _put(ws, r, [thaidate(a.date), a.name, a.amount, "statement" if a.source == "bank" else "บันทึกเอง", a.note or ""],
             {3})
    for w in qr.warnings:
        r += 1
        ws.cell(row=r, column=1, value=w)
    _widths(ws)
    ws.column_dimensions["A"].width = 34


def quarter_xlsx(qr: ledger.QuarterReport) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "ปันผล"
    _quarter_sheet(ws, qr, f"ปันผลไตรมาส {qr.quarter} ปี {qr.year_be}")
    return _to_bytes(wb)


def year_xlsx(yr: ledger.YearReport) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "รวม"
    r = _title(ws, f"สรุปรายปี {yr.year_be}", "ทรายมูลสัตวแพทย์")
    _header(ws, r, ["เดือน", "รายได้", "คืนเงิน", "รายจ่าย", "Payroll", "กำไร", "Diff"])
    ws.freeze_panes = ws.cell(row=r + 1, column=2)
    for m in yr.months:
        r += 1
        _put(ws, r, [THAI_MONTHS_FULL[m.month - 1], m.income, m.refunds, m.expenses_total, m.payroll.total,
                     m.profit.profit, m.recon_diff], {2, 3, 4, 5, 6, 7})
        if m.month % 3 == 0:
            qr = yr.quarters[m.month // 3 - 1]
            r += 1
            _put(ws, r, [f"รวมไตรมาส {qr.quarter}", sum(x.income for x in yr.months[m.month - 3:m.month]),
                         sum(x.refunds for x in yr.months[m.month - 3:m.month]),
                         sum(x.expenses_total for x in yr.months[m.month - 3:m.month]),
                         sum(x.payroll.total for x in yr.months[m.month - 3:m.month]), qr.profit, None],
                 {2, 3, 4, 5, 6}, bold=True, fill=TOTAL_FILL)
    r += 1
    _put(ws, r, ["รวมปี", yr.total("income"), yr.total("refunds"), yr.total("expenses"), yr.total("payroll"),
                 yr.total("profit"), None], {2, 3, 4, 5, 6}, bold=True, fill=TOTAL_FILL)
    _widths(ws)
    for q in yr.quarters:
        _quarter_sheet(wb.create_sheet(f"ปันผล Q{q.quarter}"), q, f"ปันผลไตรมาส {q.quarter} ปี {yr.year_be}")
    return _to_bytes(wb)


# ---------------------------------------------------------------------------- PDF
def _pdf_ctx(**extra) -> dict:
    return {"font_uri": FONT_DIR.as_uri(), "months_abbr": THAI_MONTHS_ABBR, "generated": thaidate(dt.date.today()),
            **extra}


def month_html(rep: ledger.MonthReport) -> str:
    return templates.env.get_template("export/month_pdf.html").render(_pdf_ctx(
        rep=rep, label=f"{THAI_MONTHS_FULL[rep.month - 1]} {rep.year_be}", details=ledger.payroll_details(rep),
        status_th=STATUS_TH))


def quarter_html(qr: ledger.QuarterReport) -> str:
    return templates.env.get_template("export/quarter_pdf.html").render(_pdf_ctx(qr=qr, months=THAI_MONTHS_FULL))


def year_html(yr: ledger.YearReport) -> str:
    return templates.env.get_template("export/year_pdf.html").render(_pdf_ctx(yr=yr, months=THAI_MONTHS_FULL))


def html_to_pdf(html: str) -> bytes:
    """Render HTML to PDF with WeasyPrint. Raises RuntimeError when WeasyPrint is unavailable."""
    try:
        from weasyprint import HTML
    except Exception as exc:
        raise RuntimeError("WeasyPrint ไม่พร้อมใช้งาน") from exc
    return HTML(string=html, base_url=str(STATIC_DIR)).write_pdf()


# ---------------------------------------------------------------------------- on month close
def generate_month_exports_with_warnings(db: Session, year_ad: int, month: int,
                                         out_dir: Path) -> tuple[list[Path], list[str]]:
    """Write ``saimoon-{year_be}-{month:02d}.pdf`` and ``.xlsx`` into ``out_dir`` (created if needed).

    Returns ``(paths_written, warnings)``; the PDF is skipped (with a warning) when WeasyPrint is missing."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    year_be = year_ad + 543
    rep = ledger.month_report(db, year_ad, month)
    paths: list[Path] = []
    warnings: list[str] = []
    xlsx = out_dir / month_filename(year_be, month, "xlsx")
    xlsx.write_bytes(month_xlsx(db, rep))
    paths.append(xlsx)
    pdf = out_dir / month_filename(year_be, month, "pdf")
    try:
        pdf.write_bytes(html_to_pdf(month_html(rep)))
        paths.insert(0, pdf)
    except RuntimeError as exc:
        log.warning("ข้ามการสร้าง PDF %s: %s", pdf.name, exc)
        warnings.append("ข้ามการสร้างไฟล์ PDF (WeasyPrint ไม่พร้อมใช้งาน) มีเฉพาะไฟล์ Excel")
    except Exception as exc:
        log.exception("PDF generation failed for %s", pdf.name)
        warnings.append(f"สร้างไฟล์ PDF ไม่สำเร็จ ({type(exc).__name__}) มีเฉพาะไฟล์ Excel")
    return paths, warnings


def generate_month_exports(db: Session, year_ad: int, month: int, out_dir: Path) -> list[Path]:
    """Compatibility wrapper: paths only (see :func:`generate_month_exports_with_warnings`)."""
    return generate_month_exports_with_warnings(db, year_ad, month, out_dir)[0]
