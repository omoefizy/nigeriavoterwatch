"""
Write <eval_dir>/labels.csv: one row per sheet, value columns left empty.

Only identifying columns are filled (sheet, PU, LGA, ward, file). No engine
output is ever written here, so the labels stay independent ground truth.

How to fill in:
  * Value columns: the number in FIGURES as written on the sheet. Write 0 for
    "nil", "-" or 0. Leave blank only if the item is not on the sheet.
  * party_<X>: the party's votes; leave blank if that party has no row.
  * unreadable: put 1 if a person cannot read the sheet; it is then not scored.
  * labeller, notes: free text.

    python -m app.ocr_eval.labels           # refuses to overwrite an existing file
"""
from __future__ import annotations

import argparse
import csv
import sys
from typing import Optional

from app.ocr_eval import eval_dir
from app.ocr_eval.fields import PARTIES, SUMMARY_FIELDS
from app.ocr_eval.preprocess import load_manifest

ID_COLUMNS = ["sheet_id", "pu_code", "lga", "ward", "file"]
VALUE_COLUMNS = list(SUMMARY_FIELDS) + [f"party_{p}" for p in PARTIES]
META_COLUMNS = ["unreadable", "labeller", "notes"]
COLUMNS = ID_COLUMNS + VALUE_COLUMNS + META_COLUMNS


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Create an empty labels.csv")
    ap.add_argument("--eval-dir")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args(argv)
    base = eval_dir(args.eval_dir)
    path = base / "labels.csv"
    if path.exists() and not args.overwrite:
        print(f"{path} exists; not overwriting (it may hold labels). Use --overwrite to replace it.")
        return 1
    sheets = load_manifest(base)
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        for s in sheets:
            w.writerow({"sheet_id": s["sheet_id"], "pu_code": s["pu_code"], "lga": s["lga"],
                        "ward": s["ward"], "file": f"pdfs/{s['file']}"})
    print(f"wrote {path} ({len(sheets)} rows, {len(VALUE_COLUMNS)} empty value columns)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
