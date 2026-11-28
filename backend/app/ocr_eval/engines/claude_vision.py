"""
Vision LLM engine: Claude reads the sheet and returns structured JSON.

The API key comes from the ANTHROPIC_API_KEY environment variable only and is
passed to the client explicitly, so no .env file, settings or on-disk SDK
profile is ever used.

    EC8A_CLAUDE_MODEL   default claude-opus-5-5
    EC8A_CLAUDE_EFFORT  default medium (low | medium | high | xhigh | max)

The prompt asks for a transcription, not a reconciliation: the model must
copy what is written even when the numbers do not add up. Otherwise the
validator would only be checking the model's arithmetic.
"""
from __future__ import annotations

import base64
import io
import json
import os
import time
from typing import Optional

from PIL import Image

from app.ocr_eval.engines.base import Engine, SheetImages
from app.ocr_eval.fields import (FIELD_LABELS, SUMMARY_FIELDS, FieldValue, PartyVotes,
                                 SheetExtraction, normalise_party, words_to_int)

# USD per million tokens (input, output), Anthropic list prices. Extend this
# table when another model is used; unknown models are priced as Opus 5.5.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.00, 40.00),
}
CACHE_READ_FACTOR = 0.1
CACHE_WRITE_FACTOR = 1.25

PAGE_LONG_SIDE = 2400
TABLE_LONG_SIDE = 2400

_ITEM = {
    "type": "object",
    "properties": {
        "digits": {"type": ["integer", "null"]},
        "words": {"type": ["string", "null"]},
        "confidence": {"type": "number"},
    },
    "required": ["digits", "words", "confidence"],
    "additionalProperties": False,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "fields": {
            "type": "object",
            "properties": {f: _ITEM for f in SUMMARY_FIELDS},
            "required": list(SUMMARY_FIELDS),
            "additionalProperties": False,
        },
        "parties": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"party": {"type": "string"}, **_ITEM["properties"]},
                "required": ["party", "digits", "words", "confidence"],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "string"},
    },
    "required": ["fields", "parties", "notes"],
    "additionalProperties": False,
}

SYSTEM = """You transcribe Nigerian INEC Form EC8A (statement of result at a polling unit).

Copy exactly what is written on the form. Do not calculate, correct or infer any number. If the numbers on the form do not add up, transcribe them as written anyway: a separate checker looks for inconsistencies and needs the form's real values.

For every item give:
- digits: the number written in the figures column, as an integer. Use null if the box is empty, crossed out with no replacement, or unreadable. A dash or "nil" written in figures counts as 0.
- words: the text written in the words column, copied as written (keep misspellings). Use null if empty or unreadable.
- confidence: from 0 to 1, how sure you are that `digits` is exactly right. Use 0.3 or less when you are guessing between digits, and 0.9 or more only when the figures are clear.

Summary items:
""" + "\n".join(f"- {k}: {v}" for k, v in FIELD_LABELS.items()) + """

parties: one entry per party row on the form, in the form's order, with the party acronym as printed (for example APC, LP, PDP). Include rows whose votes are 0 or blank.

notes: one or two sentences on anything that affects reading: page cut off, photo of a screen, blur, glare, overwritten figures, stamp over numbers. Empty string if nothing.

You get the full page, and when available a second, larger image of the party table cropped from the same page."""


def _image_block(path, long_side: int) -> dict:
    img = Image.open(path).convert("RGB")
    img.thumbnail((long_side, long_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(buf.getvalue()).decode()}}


def _cost(model: str, usage) -> float:
    inp, out = PRICES.get(model, PRICES["claude-opus-5-5"])
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (usage.input_tokens * inp
            + cache_read * inp * CACHE_READ_FACTOR
            + cache_write * inp * CACHE_WRITE_FACTOR
            + usage.output_tokens * out) / 1_000_000


def parse_response(sheet_id: str, data: dict, engine: str, model: str) -> SheetExtraction:
    ext = SheetExtraction(sheet_id=sheet_id, engine=engine, model=model, notes=data.get("notes") or None)
    for name in SUMMARY_FIELDS:
        item = (data.get("fields") or {}).get(name) or {}
        ext.fields[name] = FieldValue(
            digits=item.get("digits"), words=item.get("words"),
            words_value=words_to_int(item.get("words")),
            confidence=float(item.get("confidence") or 0.0),
        )
    for p in data.get("parties") or []:
        ext.parties.append(PartyVotes(
            party=normalise_party(p.get("party")) or "?",
            digits=p.get("digits"), words=p.get("words"),
            words_value=words_to_int(p.get("words")),
            confidence=float(p.get("confidence") or 0.0),
        ))
    return ext


class ClaudeVisionEngine(Engine):
    name = "claude_vision"

    def __init__(self):
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=4)
        self.model = os.environ.get("EC8A_CLAUDE_MODEL", "claude-opus-5-5")
        self.effort = os.environ.get("EC8A_CLAUDE_EFFORT", "medium")

    @classmethod
    def unavailable_reason(cls) -> Optional[str]:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return "anthropic package not installed (pip install -r requirements-eval.txt)"
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return "ANTHROPIC_API_KEY is not set in the environment"
        return None

    def extract(self, images: SheetImages) -> SheetExtraction:
        t0 = time.monotonic()
        content = [{"type": "text", "text": "Full page:"}, _image_block(images.page_path, PAGE_LONG_SIDE)]
        if images.table_path:
            content += [{"type": "text", "text": "Party table, cropped:"},
                        _image_block(images.table_path, TABLE_LONG_SIDE)]
        content.append({"type": "text", "text": "Transcribe this EC8A."})
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=SYSTEM,
                messages=[{"role": "user", "content": content}],
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": SCHEMA}},
                # On a safety decline, the API retries on a fallback model it picks
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except self._anthropic.APIError as exc:
            return SheetExtraction(sheet_id=images.sheet_id, engine=self.name, model=self.model,
                                   elapsed_s=round(time.monotonic() - t0, 2),
                                   error=f"{type(exc).__name__}: {exc}"[:500])

        served_by = resp.model
        usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
                 "cache_read_input_tokens": getattr(resp.usage, "cache_read_input_tokens", 0) or 0,
                 "served_by": served_by, "stop_reason": resp.stop_reason,
                 "request_id": getattr(resp, "_request_id", None)}
        cost = _cost(served_by, resp.usage)
        elapsed = round(time.monotonic() - t0, 2)

        if resp.stop_reason in ("refusal", "max_tokens"):
            return SheetExtraction(sheet_id=images.sheet_id, engine=self.name, model=served_by,
                                   elapsed_s=elapsed, cost_usd=cost, usage=usage,
                                   error=f"stop_reason={resp.stop_reason}")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            return SheetExtraction(sheet_id=images.sheet_id, engine=self.name, model=served_by,
                                   elapsed_s=elapsed, cost_usd=cost, usage=usage,
                                   error=f"bad JSON: {exc}")
        ext = parse_response(images.sheet_id, data, self.name, served_by)
        ext.elapsed_s, ext.cost_usd, ext.usage = elapsed, cost, usage
        return ext
