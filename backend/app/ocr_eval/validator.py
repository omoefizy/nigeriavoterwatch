"""
Reconciliation checks on one extracted sheet -> pass / fail / needs_review.

Checks:
  party_sum            sum of party votes == total valid votes
  valid_plus_rejected  valid + rejected == total used ballot papers
  digits_vs_words      every item's figures agree with its words
  accredited_le_reg    accredited <= voters on the register

Outcome:
  fail          a check fails and every value involved was read with
                confidence >= HIGH_CONFIDENCE (the sheet itself does not reconcile)
  needs_review  a check fails on a low-confidence value (may be a misread),
                a value a check needs is missing, a value has very low
                confidence, the image was flagged as poor, or the engine errored
  pass          every check ran and passed, and nothing above applies

This only judges the engine's reading. It does not write anomalies: the
production anomaly detector is unchanged.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional

from app.ocr_eval.fields import SUMMARY_FIELDS, FieldValue, SheetExtraction

HIGH_CONFIDENCE = 0.8
LOW_CONFIDENCE = 0.5
# Image flags from preprocessing that send a sheet to review even if it reconciles
REVIEW_IMAGE_FLAGS = {"screenshot", "screen_photo_suspected", "blurry", "sideways_unresolved", "orientation_unresolved",
                      "low_resolution", "preprocess_error"}

PASS, FAIL, REVIEW = "pass", "fail", "needs_review"


@dataclass
class CheckResult:
    name: str
    status: str            # "ok" | "failed" | "not_run"
    detail: str = ""
    confident: bool = True  # for a failure: were all values involved high-confidence?


@dataclass
class Validation:
    status: str
    reasons: list[str] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _conf_ok(*items: FieldValue) -> bool:
    return all(i.confidence >= HIGH_CONFIDENCE for i in items)


def validate(ext: SheetExtraction, image_flags: Optional[list[str]] = None) -> Validation:
    if ext.error:
        return Validation(REVIEW, [f"engine error: {ext.error}"])

    f = {k: ext.fields.get(k, FieldValue()) for k in SUMMARY_FIELDS}
    checks: list[CheckResult] = []
    missing: list[str] = []

    # 1. party votes sum to the total valid votes
    party_vals = [p.digits for p in ext.parties]
    if not ext.parties:
        checks.append(CheckResult("party_sum", "not_run", "no party rows read"))
        missing.append("party rows")
    elif None in party_vals or f["valid"].digits is None:
        unread = [p.party for p in ext.parties if p.digits is None]
        if f["valid"].digits is None:
            unread.append("valid")
        checks.append(CheckResult("party_sum", "not_run", f"unread: {', '.join(unread)}"))
        missing += unread
    else:
        total = sum(party_vals)
        ok = total == f["valid"].digits
        checks.append(CheckResult(
            "party_sum", "ok" if ok else "failed",
            f"parties sum {total} vs valid {f['valid'].digits}",
            confident=_conf_ok(f["valid"], *ext.parties)))

    # 2. valid + rejected == used
    v, r, u = f["valid"].digits, f["rejected"].digits, f["used"].digits
    if None in (v, r, u):
        need = [n for n in ("valid", "rejected", "used") if f[n].digits is None]
        checks.append(CheckResult("valid_plus_rejected", "not_run", f"unread: {', '.join(need)}"))
        missing += need
    else:
        ok = v + r == u
        checks.append(CheckResult(
            "valid_plus_rejected", "ok" if ok else "failed",
            f"valid {v} + rejected {r} = {v + r} vs used {u}",
            confident=_conf_ok(f["valid"], f["rejected"], f["used"])))

    # 3. figures agree with words, item by item
    items = [(k, f[k]) for k in SUMMARY_FIELDS] + [(f"party {p.party}", p) for p in ext.parties]
    disagree, unchecked = [], []
    for name, item in items:
        if item.digits is None:
            continue
        if item.words_value is None:
            unchecked.append(name)
        elif item.words_value != item.digits:
            disagree.append((name, item))
    if disagree:
        checks.append(CheckResult(
            "digits_vs_words", "failed",
            "; ".join(f"{n}: {i.digits} vs '{i.words}' ({i.words_value})" for n, i in disagree),
            confident=_conf_ok(*[i for _, i in disagree])))
    elif unchecked and len(unchecked) == sum(1 for _, i in items if i.digits is not None):
        checks.append(CheckResult("digits_vs_words", "not_run", "no words read"))
    else:
        checks.append(CheckResult(
            "digits_vs_words", "ok",
            f"{len(items) - len(unchecked)} items agree"
            + (f"; words unread for {', '.join(unchecked)}" if unchecked else "")))

    # 4. accredited does not exceed the register
    a, g = f["accredited"].digits, f["register"].digits
    if None in (a, g):
        need = [n for n in ("accredited", "register") if f[n].digits is None]
        checks.append(CheckResult("accredited_le_reg", "not_run", f"unread: {', '.join(need)}"))
        missing += need
    else:
        ok = a <= g
        checks.append(CheckResult(
            "accredited_le_reg", "ok" if ok else "failed",
            f"accredited {a} vs register {g}",
            confident=_conf_ok(f["accredited"], f["register"])))

    # ---- outcome
    reasons: list[str] = []
    hard = [c for c in checks if c.status == "failed" and c.confident]
    soft = [c for c in checks if c.status == "failed" and not c.confident]
    for c in hard:
        reasons.append(f"FAIL {c.name}: {c.detail}")
    for c in soft:
        reasons.append(f"{c.name} failed on a low-confidence value (possible misread): {c.detail}")
    for c in checks:
        if c.status == "not_run":
            reasons.append(f"{c.name} not run: {c.detail}")
    low = [k for k in SUMMARY_FIELDS if f[k].digits is not None and f[k].confidence < LOW_CONFIDENCE]
    low += [f"party {p.party}" for p in ext.parties
            if p.digits is not None and p.confidence < LOW_CONFIDENCE]
    if low:
        reasons.append(f"low confidence: {', '.join(low)}")
    bad_image = sorted(set(image_flags or []) & REVIEW_IMAGE_FLAGS)
    if bad_image:
        reasons.append(f"image flags: {', '.join(bad_image)}")

    if hard:
        status = FAIL
    elif reasons:
        status = REVIEW
    else:
        status = PASS
    return Validation(status, reasons, checks)
