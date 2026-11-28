"""
Run extraction engines on the first N sheets and report cost and time per sheet.

    python -m app.ocr_eval.run                         # every available engine, first 10 sheets
    python -m app.ocr_eval.run --engines claude_vision --limit 10

Defaults to 10 sheets; running more needs an explicit --limit. Each sheet's
result goes to <eval_dir>/runs/<engine>/<sheet_id>.json (skipped next time
unless --force), and a summary to <eval_dir>/runs/<engine>/summary.json.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.ocr_eval import eval_dir
from app.ocr_eval.engines import ENGINES, SheetImages
from app.ocr_eval.fields import SheetExtraction
from app.ocr_eval.preprocess import get_prep, load_manifest
from app.ocr_eval.validator import validate


def _summary(engine: str, results: list[dict], prep_times: list[float]) -> dict:
    ok = [r for r in results if not r["extraction"].get("error")]
    costs = [r["extraction"]["cost_usd"] for r in results]
    times = [r["extraction"]["elapsed_s"] for r in results]
    return {
        "engine": engine,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sheets": len(results),
        "errors": len(results) - len(ok),
        "status_counts": dict(Counter(r["validation"]["status"] for r in results)),
        "cost_usd_total": round(sum(costs), 4),
        "cost_usd_per_sheet_mean": round(statistics.mean(costs), 4) if costs else 0,
        "engine_seconds_per_sheet_mean": round(statistics.mean(times), 2) if times else 0,
        "engine_seconds_per_sheet_median": round(statistics.median(times), 2) if times else 0,
        "engine_seconds_per_sheet_max": round(max(times), 2) if times else 0,
        "preprocess_seconds_per_sheet_mean": round(statistics.mean(prep_times), 2) if prep_times else 0,
        "projected_cost_usd_60_sheets": round(statistics.mean(costs) * 60, 2) if costs else 0,
        "models": dict(Counter(r["extraction"].get("model") for r in results)),
    }


def run_engine(name: str, base: Path, sheets: list[dict], force: bool) -> Optional[dict]:
    cls = ENGINES[name]
    why = cls.unavailable_reason()
    if why:
        print(f"\n[{name}] skipped: {why}")
        return None
    engine = cls()
    out = base / "runs" / name
    out.mkdir(parents=True, exist_ok=True)
    print(f"\n[{name}]")
    print(f"{'sheet':6} {'status':13} {'secs':>6} {'usd':>7}  reasons")
    results, prep_times = [], []
    for s in sheets:
        prep = get_prep(base, s)
        prep_times.append(prep.elapsed_s)
        path = out / f"{s['sheet_id']}.json"
        if path.exists() and not force:
            rec = json.loads(path.read_text())
            ext = SheetExtraction.from_dict(rec["extraction"])
        else:
            if prep.error or not prep.page_path:
                ext = SheetExtraction(sheet_id=s["sheet_id"], engine=name,
                                      error=f"preprocess failed: {prep.error}")
            else:
                ext = engine.extract(SheetImages(
                    sheet_id=s["sheet_id"], page_path=Path(prep.page_path),
                    table_path=Path(prep.table_path) if prep.table_path else None))
        val = validate(ext, prep.flags)
        rec = {"sheet_id": s["sheet_id"], "pu_code": s["pu_code"], "lga": s["lga"], "ward": s["ward"],
               "image_quality": prep.quality_score, "image_flags": prep.flags,
               "extraction": ext.to_dict(), "validation": val.to_dict()}
        path.write_text(json.dumps(rec, indent=2))
        results.append(rec)
        print(f"{s['sheet_id']:6} {val.status:13} {ext.elapsed_s:6.1f} {ext.cost_usd:7.4f}  "
              f"{' | '.join(val.reasons)[:160] or '-'}")
    summary = _summary(name, results, prep_times)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--eval-dir")
    ap.add_argument("--engines", default=",".join(ENGINES),
                    help=f"comma-separated, from: {', '.join(ENGINES)}")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--force", action="store_true", help="re-run sheets that already have results")
    args = ap.parse_args(argv)

    base = eval_dir(args.eval_dir)
    sheets = load_manifest(base)[: args.limit]
    names = [n.strip() for n in args.engines.split(",") if n.strip()]
    unknown = [n for n in names if n not in ENGINES]
    if unknown:
        ap.error(f"unknown engine(s): {unknown}")

    summaries = [s for n in names if (s := run_engine(n, base, sheets, args.force))]
    if summaries:
        print("\nengine          sheets  errors  usd/sheet  s/sheet(mean/median/max)  prep s/sheet  "
              "60-sheet est.  status")
        for s in summaries:
            print(f"{s['engine']:15} {s['sheets']:6d}  {s['errors']:6d}  {s['cost_usd_per_sheet_mean']:9.4f}  "
                  f"{s['engine_seconds_per_sheet_mean']:6.1f} / {s['engine_seconds_per_sheet_median']:5.1f} / "
                  f"{s['engine_seconds_per_sheet_max']:5.1f}       {s['preprocess_seconds_per_sheet_mean']:6.2f}"
                  f"        ${s['projected_cost_usd_60_sheets']:<8}  {s['status_counts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
