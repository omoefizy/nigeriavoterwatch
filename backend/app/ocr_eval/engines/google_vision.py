"""
Google Cloud Vision engine: DOCUMENT_TEXT_DETECTION plus a layout parser.

Runs only when the file named by the GOOGLE_APPLICATION_CREDENTIALS environment
variable exists (read from the environment, not from .env/settings).

Vision returns words with boxes, not a form. The parser groups words into
visual lines and reads each line as "<label or party> <figures> <words>".
That is a baseline: it will miss values where the handwriting sits outside
the printed row, which is exactly what the evaluation is meant to measure.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Optional

from app.ocr_eval.engines.base import Engine, SheetImages
from app.ocr_eval.fields import (PARTIES, SUMMARY_FIELDS, FieldValue, PartyVotes,
                                 SheetExtraction, words_to_int)

# DOCUMENT_TEXT_DETECTION list price: USD 1.50 per 1,000 images after the
# first 1,000 free each month. Costed at list price (ignores the free tier).
USD_PER_IMAGE = 1.50 / 1000

# Checked in this order: "unused" must win over "used", "valid" over "used".
LABEL_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("register", ("register",)),
    ("accredited", ("accredited", "accreditated")),
    ("ballots_issued", ("issued",)),
    ("unused", ("unused",)),
    ("spoiled", ("spoiled", "spoilt")),
    ("rejected", ("rejected",)),
    ("valid", ("valid",)),
    ("used", ("used",)),
)
_NUM_RE = re.compile(r"^\d{1,5}$")


@dataclass
class Token:
    text: str
    confidence: float
    x: float
    y: float
    h: float


def group_lines(tokens: list[Token]) -> list[list[Token]]:
    """Cluster tokens into visual lines by vertical centre, then sort by x."""
    lines: list[list[Token]] = []
    for t in sorted(tokens, key=lambda t: t.y):
        if lines:
            last = lines[-1]
            ref = sum(u.y for u in last) / len(last)
            tol = 0.6 * max(t.h, sum(u.h for u in last) / len(last))
            if abs(t.y - ref) <= tol:
                last.append(t)
                continue
        lines.append([t])
    return [sorted(line, key=lambda t: t.x) for line in lines]


def _read_value(tokens: list[Token]) -> FieldValue:
    """First standalone number = figures; the number words after it = words."""
    fv = FieldValue()
    for i, t in enumerate(tokens):
        txt = t.text.strip(".,:;|")
        if _NUM_RE.match(txt):
            fv.digits, fv.confidence = int(txt), round(t.confidence, 3)
            rest = [u.text for u in tokens[i + 1:] if re.match(r"^[A-Za-z\-]+$", u.text)]
            # keep the longest leading run that still parses as a number
            for j in range(len(rest), 0, -1):
                v = words_to_int(" ".join(rest[:j]))
                if v is not None:
                    fv.words, fv.words_value = " ".join(rest[:j]), v
                    break
            return fv
    return fv


def parse_lines(lines: list[list[Token]]) -> tuple[dict[str, FieldValue], list[PartyVotes]]:
    fields: dict[str, FieldValue] = {}
    parties: dict[str, PartyVotes] = {}
    for line in lines:
        words = [t.text for t in line]
        lower = " ".join(words).lower()
        # 1. summary row: contains a label keyword
        label, keys = None, ()
        for name, keys in LABEL_KEYWORDS:
            if name == "used" and ("unused" in lower or "valid" in lower):
                continue
            if any(k in lower for k in keys):
                label = name
                break
        if label:
            if label not in fields:
                # read after the keyword, so the printed item number ("1.") is skipped
                at = max(i for i, w in enumerate(words) if any(k in w.lower() for k in keys))
                fv = _read_value(line[at + 1:])
                if fv.digits is not None:
                    fields[label] = fv
            continue
        # 2. party row: an acronym in the first two tokens (a row number may come first)
        lead = [re.sub(r"[^A-Z]", "", w.upper()) for w in words[:2]]
        idx = next((i for i, p in enumerate(lead) if p in PARTIES), None)
        if idx is None or lead[idx] in parties:
            continue
        fv = _read_value(line[idx + 1:])
        if fv.digits is not None:
            parties[lead[idx]] = PartyVotes(party=lead[idx], digits=fv.digits, words=fv.words,
                                            words_value=fv.words_value, confidence=fv.confidence)
    for name in SUMMARY_FIELDS:
        fields.setdefault(name, FieldValue())
    order = {p: i for i, p in enumerate(PARTIES)}
    return fields, sorted(parties.values(), key=lambda p: order.get(p.party, 99))


class GoogleVisionEngine(Engine):
    name = "google_vision"

    def __init__(self):
        from google.cloud import vision
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_file(
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
        self._vision = vision
        self.client = vision.ImageAnnotatorClient(credentials=creds)

    @classmethod
    def unavailable_reason(cls) -> Optional[str]:
        path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if not path:
            return "GOOGLE_APPLICATION_CREDENTIALS is not set in the environment"
        if not os.path.isfile(path):
            return "the GOOGLE_APPLICATION_CREDENTIALS file does not exist"
        try:
            from google.cloud import vision  # noqa: F401
        except ImportError:
            return "google-cloud-vision not installed"
        return None

    def extract(self, images: SheetImages) -> SheetExtraction:
        t0 = time.monotonic()
        ext = SheetExtraction(sheet_id=images.sheet_id, engine=self.name, model="document_text_detection")
        try:
            resp = self.client.document_text_detection(
                image=self._vision.Image(content=images.page_path.read_bytes()))
            ext.cost_usd = USD_PER_IMAGE
            if resp.error.message:
                raise RuntimeError(resp.error.message)
            tokens = []
            for page in resp.full_text_annotation.pages:
                for block in page.blocks:
                    for para in block.paragraphs:
                        for word in para.words:
                            vs = word.bounding_box.vertices
                            ys = [v.y for v in vs]
                            tokens.append(Token(
                                text="".join(s.text for s in word.symbols),
                                confidence=word.confidence,
                                x=sum(v.x for v in vs) / 4, y=sum(ys) / 4,
                                h=max(1, max(ys) - min(ys)),
                            ))
            ext.fields, ext.parties = parse_lines(group_lines(tokens))
            ext.usage = {"images": 1, "words": len(tokens)}
        except Exception as exc:
            ext.error = f"{type(exc).__name__}: {exc}"[:500]
        ext.elapsed_s = round(time.monotonic() - t0, 2)
        return ext
