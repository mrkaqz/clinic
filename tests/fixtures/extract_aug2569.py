"""Extract RAW typed inputs of sheet 'ส.ค.' (Aug 2569) from the workbook into aug2569.json.

Only typed values are taken (plus simple `=a+b+c` / `=SUM(range)` sums which are evaluated here);
formulas such as F/G/H/I/L/M/N are NOT read - the tests recompute them. Money -> integer satang.

Usage: python tests/fixtures/extract_aug2569.py [path-to-xlsx]
"""
import json
import re
import sys
from pathlib import Path

import openpyxl

DEFAULT_XLSX = Path(__file__).resolve().parents[3] / "รายรับ-รายจ่าย 2569.xlsx"
OUT = Path(__file__).with_name("aug2569.json")
SHEET = "ส.ค."
_SIMPLE = re.compile(r"^=[\d.+\-\s]+$")
_SUM = re.compile(r"^=SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)$")


def num(ws, value) -> float:
    """Numeric value of a typed cell: number, empty, '=a+b+c' or '=SUM(range)' over typed cells."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        if _SIMPLE.match(value):
            return float(sum(float(t) for t in re.findall(r"[+-]?\s*[\d.]+", value.replace(" ", ""))))
        m = _SUM.match(value)
        if m:
            total = 0.0
            for row in ws[f"{m.group(1)}{m.group(2)}:{m.group(3)}{m.group(4)}"]:
                for c in row:
                    total += num(ws, c.value)
            return total
    raise ValueError(f"unsupported cell value {value!r}")


def sat(x: float) -> int:
    return round(x * 100)


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_XLSX
    ws = openpyxl.load_workbook(path, data_only=False)[SHEET]
    days = []
    for r in range(5, 36):
        days.append({
            "day": r - 4,
            "date": ws.cell(r, 1).value.date().isoformat(),
            "surgery_nat": sat(num(ws, ws[f"D{r}"].value)),
            "surgery_bee": sat(num(ws, ws[f"E{r}"].value)),
            "us": sat(num(ws, ws[f"K{r}"].value)),
            "petshop": sat(num(ws, ws[f"O{r}"].value)),
            "offsite": sat(num(ws, ws[f"P{r}"].value)),
            "total": sat(num(ws, ws[f"Q{r}"].value)),
            "ot_nat": sat(num(ws, ws[f"BA{r}"].value)),
            "ot_ko": sat(num(ws, ws[f"BB{r}"].value)),
            "pt": sat(num(ws, ws[f"BC{r}"].value)),
        })
    expenses = []
    for r in range(4, 60):
        amt = sat(num(ws, ws[f"V{r}"].value))
        note = ws[f"W{r}"].value
        d = ws[f"U{r}"].value
        if amt or note:
            expenses.append({"row": r, "date": d.date().isoformat() if hasattr(d, "date") else None,
                             "amount": amt, "note": note})
    out = {
        "month_be": [2569, 8],
        "salaries": {"nat": sat(num(ws, ws["AA4"].value)), "bee": sat(num(ws, ws["AA5"].value)),
                     "ko": sat(num(ws, ws["AA7"].value))},
        "days": days,
        "expenses": expenses,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("wrote", OUT, len(days), "days", len(expenses), "expenses")


if __name__ == "__main__":
    main()
