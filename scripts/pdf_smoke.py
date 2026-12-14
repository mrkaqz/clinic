"""CI smoke test, run inside the built image: WeasyPrint + Sarabun + Thai text, and the real month PDF.

    docker run --rm -e DATA_DIR=/tmp/d -e APP_ENV=dev -v "$PWD/scripts:/scripts:ro" IMAGE python /scripts/pdf_smoke.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("DATA_DIR", "/tmp/d")
os.environ.setdefault("APP_ENV", "dev")
os.environ.setdefault("APP_SECRET_KEY", "ci-smoke-secret-key-ci-smoke-secret")
os.environ.setdefault("DISABLE_SCHEDULER", "1")
Path(os.environ["DATA_DIR"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, os.getcwd())  # image WORKDIR /app holds the app package

import pdfplumber  # noqa: E402
from weasyprint import HTML  # noqa: E402

THAI = "ทดสอบ"
FONT_DIR = Path("/app/app/static/fonts")


def extract(path: Path) -> tuple[str, set[str]]:
    with pdfplumber.open(path) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
        fonts = {c.get("fontname", "") for p in pdf.pages for c in p.chars}
    return text, fonts


def check_font_text() -> None:
    html = f"""<!doctype html><html lang="th"><head><meta charset="utf-8"><style>
@font-face{{font-family:"SarabunPdf";font-weight:400;src:url("{FONT_DIR.as_uri()}/Sarabun-Regular.ttf")}}
body{{font-family:"SarabunPdf",sans-serif}}</style></head><body><p>{THAI} 1,234.50</p></body></html>"""
    out = Path("/tmp/t.pdf")
    out.write_bytes(HTML(string=html).write_pdf())
    assert out.stat().st_size > 1000, f"pdf too small: {out.stat().st_size}"
    text, fonts = extract(out)
    print("font-test text:", repr(text), "fonts:", fonts)
    assert THAI in text, "Thai text did not round-trip through the PDF"
    assert any("Sarabun" in f for f in fonts), f"Sarabun not embedded: {fonts}"


def check_month_pdf() -> None:
    from app import db
    from app.main import create_app
    from app.services import export, ledger

    create_app()  # configures the DB and runs alembic upgrade head on the empty temp DB
    with db.SessionLocal() as s:
        pdf = export.html_to_pdf(export.month_html(ledger.month_report(s, 2026, 8)))
    out = Path("/tmp/month.pdf")
    out.write_bytes(pdf)
    assert out.stat().st_size > 1000, f"month pdf too small: {out.stat().st_size}"
    text, fonts = extract(out)
    print("month pdf fonts:", fonts)
    print("month pdf text sample:", repr(text[:200]))
    # pdfminer may reorder Thai combining vowels (e.g. the ิ in สิงหาคม), so check mark-free fragments
    assert "2569" in text and "หาคม" in text, "month label missing from the month PDF"
    assert any("Sarabun" in f for f in fonts), f"Sarabun not embedded in month PDF: {fonts}"


if __name__ == "__main__":
    check_font_text()
    check_month_pdf()
    print("PDF smoke OK")
    sys.exit(0)
