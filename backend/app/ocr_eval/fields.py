"""
EC8A field definitions, the per-sheet extraction record, and number-word parsing.

Every numeric item on an EC8A is written twice: in figures and in words. Engines
return both as read; `words_value` is always computed here from the words text,
never taken from the engine, so the digits-vs-words check is independent of
whatever the engine believes the number is.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

# Summary items, in EC8A order
SUMMARY_FIELDS: tuple[str, ...] = (
    "register",        # number of voters on the register
    "accredited",      # number of accredited voters
    "ballots_issued",  # number of ballot papers issued to the polling unit
    "unused",          # number of unused ballot papers
    "spoiled",         # number of spoiled ballot papers
    "rejected",        # number of rejected ballots
    "valid",           # total number of valid votes
    "used",            # total number of used ballot papers
)

FIELD_LABELS = {
    "register": "Number of voters on the register",
    "accredited": "Number of accredited voters",
    "ballots_issued": "Number of ballot papers issued to the polling unit",
    "unused": "Number of unused ballot papers",
    "spoiled": "Number of spoiled ballot papers",
    "rejected": "Number of rejected ballots",
    "valid": "Total number of valid votes",
    "used": "Total number of used ballot papers",
}

# The 18 parties registered for the 2023 general elections, in ballot order.
# Used for labels.csv columns and to normalise party names read from a sheet.
PARTIES: tuple[str, ...] = (
    "A", "AA", "AAC", "ADC", "ADP", "APC", "APGA", "APM", "APP",
    "BP", "LP", "NNPP", "NRM", "PDP", "PRP", "SDP", "YPP", "ZLP",
)


def normalise_party(name: str | None) -> Optional[str]:
    if not name:
        return None
    s = re.sub(r"[^A-Z]", "", name.upper())
    return s if s in PARTIES else (s or None)


@dataclass
class FieldValue:
    digits: Optional[int] = None       # value read from the figures column
    words: Optional[str] = None        # words exactly as written
    words_value: Optional[int] = None  # parsed from `words` here, not by the engine
    confidence: float = 0.0            # engine's 0..1 confidence for this item

    @property
    def value(self) -> Optional[int]:
        """The value the harness scores: the figures, else the words."""
        return self.digits if self.digits is not None else self.words_value


@dataclass
class PartyVotes(FieldValue):
    party: str = ""


@dataclass
class SheetExtraction:
    sheet_id: str
    engine: str
    model: Optional[str] = None
    fields: dict[str, FieldValue] = field(default_factory=dict)
    parties: list[PartyVotes] = field(default_factory=list)
    notes: Optional[str] = None        # anything the engine reports about legibility
    elapsed_s: float = 0.0
    cost_usd: float = 0.0
    usage: dict = field(default_factory=dict)
    error: Optional[str] = None

    def party(self, name: str) -> Optional[PartyVotes]:
        for p in self.parties:
            if p.party == name:
                return p
        return None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SheetExtraction":
        d = dict(d)
        d["fields"] = {k: FieldValue(**v) for k, v in (d.get("fields") or {}).items()}
        d["parties"] = [PartyVotes(**p) for p in (d.get("parties") or [])]
        return cls(**d)


# ---------------------------------------------------------------------------
# Number words -> int
# ---------------------------------------------------------------------------

_UNITS = {
    "zero": 0, "nil": 0, "none": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_FILLER = {"and", "only", "votes", "vote", "ballots", "ballot", "papers"}
_VOCAB = list(_UNITS) + list(_TENS) + list(_SCALES)
# Common handwriting spellings that fuzzy matching gets wrong or misses
_ALIASES = {"fourty": "forty", "nill": "nil", "ninty": "ninety", "thousands": "thousand",
            "hundreds": "hundred", "zero.": "zero"}


def _word(tok: str) -> Optional[str]:
    tok = _ALIASES.get(tok, tok)
    if tok in _UNITS or tok in _TENS or tok in _SCALES or tok in _FILLER:
        return tok
    if len(tok) < 3:
        return None
    match = difflib.get_close_matches(tok, _VOCAB, n=1, cutoff=0.8)
    return match[0] if match else None


def words_to_int(text: str | None) -> Optional[int]:
    """Parse English number words ("One hundred and twenty-three", "Nil") to an int.

    Returns None when the text holds anything that is not a number word, so an
    unreadable or partly read value is never turned into a confident number.
    """
    if text is None:
        return None
    s = text.strip().lower()
    if not s:
        return None
    if re.fullmatch(r"[\d,\s]+", s):          # someone wrote figures in the words box
        return int(re.sub(r"\D", "", s)) if re.search(r"\d", s) else None
    tokens = [t for t in re.split(r"[\s\-,./]+", s) if t]
    total, current, seen = 0, 0, False
    for raw in tokens:
        w = _word(raw)
        if w is None:
            return None
        if w in _FILLER:
            continue
        seen = True
        if w in _UNITS:
            current += _UNITS[w]
        elif w in _TENS:
            current += _TENS[w]
        elif w == "hundred":
            current = (current or 1) * 100
        else:  # thousand / million
            total += (current or 1) * _SCALES[w]
            current = 0
    return total + current if seen else None
