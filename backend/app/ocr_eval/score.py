"""
Score each engine's results against the filled-in labels.csv.

    python -m app.ocr_eval.score
    python -m app.ocr_eval.score --engines claude_vision --json scores.json

A sheet is scored when it has a results file and at least one labelled value,
and is not marked unreadable. A labelled value is correct when the engine's
value (its figures, else its words) equals the label exactly; a value the
engine did not read counts as wrong.

Metrics per engine:
  field accuracy           correct labelled values / labelled values (also per field)
  sheet accuracy           sheets with every labelled value correct / scored sheets
  wrong-but-passed rate    sheets that reconciled ("pass") yet hold at least one
                           wrong value / sheets that passed. Also reported per value.
                           This is the dangerous case: a misread that the
                           checks cannot see.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

from app.ocr_eval import eval_dir
from app.ocr_eval.engines import ENGINES
from app.ocr_eval.fields import SheetExtraction
from app.ocr_eval.labels import VALUE_COLUMNS


def load_labels(path: Path) -> dict[str, dict[str, int]]:
    """sheet_id -> {column: true value}, only labelled, readable sheets."""
    out: dict[str, dict[str, int]] = {}
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            if (row.get("unreadable") or "").strip() in ("1", "yes", "true", "y"):
                continue
            vals = {}
            for col in VALUE_COLUMNS:
                raw = (row.get(col) or "").strip().replace(",", "")
                if raw:
                    try:
                        vals[col] = int(raw)
                    except ValueError:
                        raise SystemExit(f"labels.csv {row['sheet_id']} {col}: {raw!r} is not a whole number")
            if vals:
                out[row["sheet_id"]] = vals
    return out


def predicted(ext: SheetExtraction, column: str) -> Optional[int]:
    if column.startswith("party_"):
        p = ext.party(column[len("party_"):])
        return p.value if p else None
    fv = ext.fields.get(column)
    return fv.value if fv else None


def score_engine(results_dir: Path, labels: dict[str, dict[str, int]]) -> Optional[dict]:
    per_field = defaultdict(lambda: [0, 0])  # column -> [correct, total]
    sheets = sheets_ok = 0
    passed = passed_wrong = passed_values = passed_values_wrong = 0
    by_status = defaultdict(lambda: [0, 0])  # status -> [sheets, sheets all correct]
    wrong_examples = []
    for sheet_id, truth in sorted(labels.items()):
        path = results_dir / f"{sheet_id}.json"
        if not path.exists():
            continue
        rec = json.loads(path.read_text())
        ext = SheetExtraction.from_dict(rec["extraction"])
        status = rec["validation"]["status"]
        sheets += 1
        wrong = []
        for col, true in truth.items():
            pred = predicted(ext, col)
            per_field[col][1] += 1
            if pred == true:
                per_field[col][0] += 1
            else:
                wrong.append((col, pred, true))
        all_ok = not wrong
        sheets_ok += all_ok
        by_status[status][0] += 1
        by_status[status][1] += all_ok
        if status == "pass":
            passed += 1
            passed_wrong += bool(wrong)
            passed_values += len(truth)
            passed_values_wrong += len(wrong)
            for col, pred, true in wrong:
                wrong_examples.append({"sheet_id": sheet_id, "field": col, "engine": pred, "label": true})
    if not sheets:
        return None
    total = sum(t for _, t in per_field.values())
    correct = sum(c for c, _ in per_field.values())
    return {
        "sheets_scored": sheets,
        "field_accuracy": round(correct / total, 4),
        "values_scored": total,
        "sheet_accuracy": round(sheets_ok / sheets, 4),
        "sheets_passed": passed,
        "wrong_but_passed_sheet_rate": round(passed_wrong / passed, 4) if passed else None,
        "wrong_but_passed_value_rate": (round(passed_values_wrong / passed_values, 4)
                                        if passed_values else None),
        "wrong_values_in_passed_sheets": wrong_examples,
        "per_field_accuracy": {c: round(k / t, 4) for c, (k, t) in sorted(per_field.items())},
        "per_field_counts": {c: t for c, (_, t) in sorted(per_field.items())},
        "sheet_accuracy_by_status": {s: {"sheets": n, "all_correct": k} for s, (n, k) in by_status.items()},
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--eval-dir")
    ap.add_argument("--engines", default=",".join(ENGINES))
    ap.add_argument("--json", help="also write the full scores to this file")
    args = ap.parse_args(argv)
    base = eval_dir(args.eval_dir)
    labels = load_labels(base / "labels.csv")
    if not labels:
        print("labels.csv has no labelled sheets yet; fill in the value columns first.")
        return 1
    print(f"{len(labels)} labelled sheets")
    all_scores = {}
    for name in [n.strip() for n in args.engines.split(",") if n.strip()]:
        s = score_engine(base / "runs" / name, labels)
        if s is None:
            print(f"\n[{name}] no results for labelled sheets")
            continue
        all_scores[name] = s
        wbp = s["wrong_but_passed_sheet_rate"]
        print(f"\n[{name}] sheets scored: {s['sheets_scored']}")
        print(f"  field accuracy        {s['field_accuracy']:.1%}  ({s['values_scored']} values)")
        print(f"  sheet accuracy        {s['sheet_accuracy']:.1%}")
        print(f"  passed reconciliation {s['sheets_passed']} sheets; wrong-but-passed: "
              + ("n/a" if wbp is None else f"{wbp:.1%} of sheets, "
                 f"{s['wrong_but_passed_value_rate']:.1%} of values"))
        print("  by status: " + ", ".join(f"{k} {v['all_correct']}/{v['sheets']} fully correct"
                                         for k, v in s["sheet_accuracy_by_status"].items()))
        worst = sorted(s["per_field_accuracy"].items(), key=lambda kv: kv[1])[:6]
        print("  weakest fields: " + ", ".join(f"{c} {a:.0%}" for c, a in worst))
    if args.json and all_scores:
        Path(args.json).write_text(json.dumps(all_scores, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
