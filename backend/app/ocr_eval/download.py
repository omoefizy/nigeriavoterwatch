"""
Download an EC8A sample for OCR evaluation.

Read-only with respect to MongoDB and the image hash chain:
  * scrape_log is read with a plain Motor query (no init_beanie, which can
    create indexes); nothing is inserted or updated.
  * Requests go through IRevScraper's own `_api_get` / `_download`, so they get
    the same 1-request-per-interval throttle, Retry-After backoff, per-host
    failure skipping, no-redirect rule and PDF/JPEG/PNG magic-byte check.
    The scraper's `run()` is never called, so no run record, no scrape_log
    rows and no chain extension.
  * Document URLs are tried in the scraper's host order (_URL_FIELDS).

Sample: PUs already in scrape_log for the election, plus PUs fetched read-only
from the IReV API for other LGAs (scrape_log currently covers only one LGA).
The manifest records which source each sheet came from.

    python -m app.ocr_eval.download --count 60
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from motor.motor_asyncio import AsyncIOMotorClient

from app.config import settings
from app.ocr_eval import DEFAULT_ELECTION_ID, eval_dir
from app.scrapers.irev_scraper import _URL_FIELDS, IRevScraper

_WARD_RE = re.compile(r"/lga/([0-9a-f]{24})/ward/([0-9a-f]{24})")


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")


async def _scrape_log_units(election_id: str) -> list[dict]:
    """PUs with a downloaded document in scrape_log (read only)."""
    db = AsyncIOMotorClient(settings.mongodb_uri)[settings.mongodb_db_name]
    cursor = db.scrape_log.find(
        {"election_id": election_id, "document_status": "downloaded", "pu_code": {"$ne": None}},
        {"_id": 0, "pu_code": 1, "pu_name": 1, "lga_name": 1, "ward_name": 1,
         "portal_url": 1, "image_hash_sha256": 1},
    )
    seen: dict[str, dict] = {}
    async for row in cursor:
        seen.setdefault(row["pu_code"], row)  # first entry per PU is enough
    return list(seen.values())


def _round_robin(groups: dict[str, list], take: int) -> list:
    """Take items one group at a time so a short list still spans every group."""
    out, queues = [], {k: list(v) for k, v in groups.items()}
    while len(out) < take and any(queues.values()):
        for k in list(queues):
            if queues[k] and len(out) < take:
                out.append(queues[k].pop(0))
    return out


class SampleDownloader:
    def __init__(self, *, election_id: str, out_dir: Path, count: int,
                 from_scrape_log: int, other_lgas: int, wards_per_lga: int, seed: int):
        self.election_id = election_id
        self.out_dir = out_dir
        self.pdf_dir = out_dir / "pdfs"
        self.count = count
        self.from_scrape_log = from_scrape_log
        self.other_lgas = other_lgas
        self.wards_per_lga = wards_per_lga
        self.rng = random.Random(seed)
        # Never run(): only its throttled HTTP helpers are used
        self.scraper = IRevScraper(election_ids=[election_id], dry_run=True, write_snapshot=False)

    async def _ward_pus(self, ward_id: str) -> list[dict]:
        return (await self.scraper._api_get(
            f"/elections/{self.election_id}/pus", params={"ward": ward_id}))["data"]

    @staticmethod
    def _candidates(rec: dict) -> list[tuple[str, str]]:
        doc = rec.get("document") or {}
        return [(f, doc[f]) for f in _URL_FIELDS if doc.get(f)]

    async def _plan(self) -> dict[str, list[dict]]:
        """Candidate PUs grouped by LGA, each carrying its document URLs."""
        groups: dict[str, list[dict]] = defaultdict(list)

        # 1. PUs already in scrape_log, spread over their wards
        logged = await _scrape_log_units(self.election_id)
        by_ward: dict[tuple, list[dict]] = defaultdict(list)
        for row in logged:
            m = _WARD_RE.search(row.get("portal_url") or "")
            if m:
                by_ward[(row["lga_name"], row["ward_name"], m.group(2))].append(row)
        logged_lgas = {k[0] for k in by_ward}
        print(f"scrape_log: {len(logged)} PUs, LGAs={sorted(logged_lgas)}, wards={len(by_ward)}")

        ward_keys = list(by_ward)
        self.rng.shuffle(ward_keys)
        per_ward: dict[tuple, list[dict]] = {}
        for key in ward_keys:
            lga, ward, ward_id = key
            api_by_code = {(r.get("polling_unit") or {}).get("pu_code") or r.get("pu_code"): r
                           for r in await self._ward_pus(ward_id)}
            rows = list(by_ward[key])
            self.rng.shuffle(rows)
            per_ward[key] = []
            for row in rows:
                rec = api_by_code.get(row["pu_code"])
                if rec and self._candidates(rec):
                    per_ward[key].append({
                        "source": "scrape_log", "lga": lga, "ward": ward, "pu_code": row["pu_code"],
                        "pu_name": row.get("pu_name"), "candidates": self._candidates(rec),
                        "scrape_log_sha256": row.get("image_hash_sha256"),
                    })
        # interleave wards; keep extras as replacements for failed downloads
        for lga in logged_lgas:
            wards = {k: v for k, v in per_ward.items() if k[0] == lga}
            groups[lga] = _round_robin(wards, 10_000)

        # 2. Other LGAs, read-only from the API
        lgas = (await self.scraper._api_get(f"/elections/{self.election_id}/lga"))["data"]
        others = [e for e in lgas if (e.get("lga") or {}).get("name") not in logged_lgas]
        self.rng.shuffle(others)
        for entry in others[: self.other_lgas]:
            lga_name = (entry.get("lga") or {}).get("name") or "?"
            wards = list(entry.get("wards") or [])
            self.rng.shuffle(wards)
            ward_lists: dict[str, list[dict]] = {}
            for ward in wards[: self.wards_per_lga]:
                pus = [r for r in await self._ward_pus(ward["_id"]) if self._candidates(r)]
                self.rng.shuffle(pus)
                ward_lists[ward.get("name") or ward["_id"]] = [{
                    "source": "irev_api", "lga": lga_name, "ward": ward.get("name"),
                    "pu_code": (r.get("polling_unit") or {}).get("pu_code") or r.get("pu_code"),
                    "pu_name": (r.get("polling_unit") or {}).get("name") or r.get("name"),
                    "candidates": self._candidates(r), "scrape_log_sha256": None,
                } for r in pus]
            groups[lga_name] = _round_robin(ward_lists, 10_000)
        return groups

    async def _fetch(self, unit: dict, sheet_id: str) -> Optional[dict]:
        save_to = self.pdf_dir / f"{sheet_id}_{_safe(unit['pu_code'] or 'unknown')}"
        attempts = []
        for field_name, url in unit["candidates"]:
            res = await self.scraper._download(url, save_to)
            attempts.append(f"{field_name}: {res.reason or res.http_status}")
            if res.ok:
                return {
                    "url": res.url, "source_url_field": field_name, "sha256": res.sha256,
                    "size": res.size, "content_type": res.content_type,
                    "file": Path(res.saved_path).name,
                    "matches_scrape_log_hash": (None if not unit["scrape_log_sha256"]
                                                else unit["scrape_log_sha256"] == res.sha256),
                }
        print(f"  ! {unit['pu_code']} failed: {'; '.join(attempts)}")
        return None

    async def run(self) -> list[dict]:
        self.pdf_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = self.out_dir / "manifest.json"
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=15.0),
            follow_redirects=False,
            headers={"User-Agent": settings.scraper_user_agent, "Accept-Language": "en-NG,en;q=0.9"},
        ) as http:
            self.scraper._http = http
            groups = await self._plan()

            quota: dict[str, int] = {}
            logged_lgas = [k for k, v in groups.items() if v and v[0]["source"] == "scrape_log"]
            other = [k for k in groups if k not in logged_lgas]
            for k in logged_lgas:
                quota[k] = self.from_scrape_log // max(len(logged_lgas), 1)
            rest = self.count - sum(quota.values())
            for i, k in enumerate(other):
                quota[k] = rest // len(other) + (1 if i < rest % len(other) else 0)
            print("quota per LGA:", quota)

            got: dict[str, list[dict]] = defaultdict(list)
            n = 0
            for lga, units in groups.items():
                for unit in units:
                    if len(got[lga]) >= quota.get(lga, 0):
                        break
                    n += 1
                    tmp_id = f"T{n:03d}"
                    print(f"[{n}] {lga} / {unit['ward']} / {unit['pu_code']}")
                    dl = await self._fetch(unit, tmp_id)
                    if dl:
                        got[lga].append({**{k: v for k, v in unit.items() if k != "candidates"}, **dl})

        # Final order: round-robin over LGAs, so "the first 10" spans the LGAs
        ordered = _round_robin(dict(got), self.count)
        sheets = []
        for i, unit in enumerate(ordered, 1):
            sheet_id = f"S{i:02d}"
            old = self.pdf_dir / unit["file"]
            new = self.pdf_dir / f"{sheet_id}_{_safe(unit['pu_code'])}{old.suffix}"
            old.rename(new)
            sheets.append({"sheet_id": sheet_id, **unit, "file": new.name})
        for leftover in self.pdf_dir.glob("T[0-9][0-9][0-9]_*"):
            leftover.unlink()  # downloaded but over quota

        manifest = {
            "election_id": self.election_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "note": "Downloaded for OCR evaluation only. No MongoDB writes; image chain untouched.",
            "sheets": sheets,
        }
        manifest_path.write_text(json.dumps(manifest, indent=2))
        return sheets


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--election-id", default=DEFAULT_ELECTION_ID)
    ap.add_argument("--eval-dir")
    ap.add_argument("--count", type=int, default=60)
    ap.add_argument("--from-scrape-log", type=int, default=15,
                    help="how many sheets to take from PUs already in scrape_log")
    ap.add_argument("--other-lgas", type=int, default=9)
    ap.add_argument("--wards-per-lga", type=int, default=2)
    ap.add_argument("--seed", type=int, default=2023)
    args = ap.parse_args(argv)

    out = eval_dir(args.eval_dir)
    if (out / "manifest.json").exists():
        print(f"{out / 'manifest.json'} already exists; delete it to re-sample.")
        return 1
    sheets = asyncio.run(SampleDownloader(
        election_id=args.election_id, out_dir=out, count=args.count,
        from_scrape_log=args.from_scrape_log, other_lgas=args.other_lgas,
        wards_per_lga=args.wards_per_lga, seed=args.seed,
    ).run())
    lgas = {s["lga"] for s in sheets}
    wards = {(s["lga"], s["ward"]) for s in sheets}
    print(f"\n{len(sheets)} sheets, {len(lgas)} LGAs, {len(wards)} wards -> {out / 'pdfs'}")
    mism = [s["sheet_id"] for s in sheets if s.get("matches_scrape_log_hash") is False]
    if mism:
        print(f"NOTE: hash differs from scrape_log for {mism} (not flagged anywhere; eval only)")
    return 0 if len(sheets) == args.count else 2


if __name__ == "__main__":
    sys.exit(main())
