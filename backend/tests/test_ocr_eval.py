"""Unit tests for the EC8A OCR evaluation harness (no network, no DB)."""
import csv
import json

import pytest

from app.ocr_eval.engines.claude_vision import parse_response
from app.ocr_eval.engines.google_vision import Token, group_lines, parse_lines
from app.ocr_eval.fields import SUMMARY_FIELDS, FieldValue, PartyVotes, SheetExtraction, words_to_int
from app.ocr_eval.labels import COLUMNS
from app.ocr_eval.score import load_labels, score_engine
from app.ocr_eval.validator import FAIL, PASS, REVIEW, validate


@pytest.mark.parametrize("text,expected", [
    ("Nil", 0), ("zero", 0), ("One", 1), ("twenty-one", 21), ("Fourty five", 45),
    ("One hundred and twenty three", 123), ("Two Thousand, Five Hundred and Six", 2506),
    ("hundred", 100), ("Three Hundred Votes Only", 300), ("1,204", 1204),
    ("Nintey", 90), ("", None), (None, None), ("illegible", None), ("one hundred blah", None),
])
def test_words_to_int(text, expected):
    assert words_to_int(text) == expected


def _fv(v, conf=0.95, words=True):
    from app.ocr_eval.fields import words_to_int as w
    text = {0: "nil", 5: "five", 10: "ten", 20: "twenty", 30: "thirty", 35: "thirty five",
            40: "forty", 100: "one hundred", 400: "four hundred", 500: "five hundred"}.get(v)
    return FieldValue(digits=v, words=text if words else None,
                      words_value=w(text) if words else None, confidence=conf)


def _sheet(**over):
    f = {"register": _fv(500), "accredited": _fv(100), "ballots_issued": _fv(500),
         "unused": _fv(400), "spoiled": _fv(0), "rejected": _fv(5), "valid": _fv(35), "used": _fv(40)}
    f.update(over.pop("fields", {}))
    parties = over.pop("parties", None) or [
        PartyVotes(party="APC", digits=20, words="twenty", words_value=20, confidence=0.95),
        PartyVotes(party="LP", digits=10, words="ten", words_value=10, confidence=0.95),
        PartyVotes(party="PDP", digits=5, words="five", words_value=5, confidence=0.95),
    ]
    return SheetExtraction(sheet_id="S01", engine="t", fields=f, parties=parties, **over)


def test_clean_sheet_passes():
    v = validate(_sheet())
    assert v.status == PASS, v.reasons
    assert all(c.status == "ok" for c in v.checks)


def test_party_sum_mismatch_fails_when_confident():
    v = validate(_sheet(fields={"valid": _fv(40), "used": _fv(45)}))
    assert v.status == FAIL
    assert any("party_sum" in r for r in v.reasons)


def test_low_confidence_mismatch_is_review_not_fail():
    v = validate(_sheet(fields={"valid": _fv(40, conf=0.4), "used": _fv(45)}))
    assert v.status == REVIEW
    assert any("possible misread" in r for r in v.reasons)


def test_valid_plus_rejected_vs_used():
    v = validate(_sheet(fields={"used": _fv(100)}))
    assert v.status == FAIL
    assert any("valid_plus_rejected" in r for r in v.reasons)


def test_digits_words_disagree():
    bad = FieldValue(digits=35, words="thirty", words_value=30, confidence=0.9)
    v = validate(_sheet(fields={"valid": bad}))
    assert v.status == FAIL
    assert any("digits_vs_words" in r for r in v.reasons)


def test_overaccreditation():
    v = validate(_sheet(fields={"accredited": _fv(500), "register": _fv(400)}))
    assert v.status == FAIL
    assert any("accredited_le_reg" in r for r in v.reasons)


def test_missing_value_needs_review():
    v = validate(_sheet(fields={"rejected": FieldValue()}))
    assert v.status == REVIEW
    assert any("not run" in r for r in v.reasons)


def test_bad_image_flag_needs_review_even_if_reconciled():
    v = validate(_sheet(), image_flags=["screen_photo_suspected"])
    assert v.status == REVIEW


def test_engine_error_needs_review():
    v = validate(SheetExtraction(sheet_id="S01", engine="t", error="boom"))
    assert v.status == REVIEW


def test_parse_response_computes_words_value_itself():
    data = {"fields": {k: {"digits": 7, "words": "seven", "confidence": 0.9} for k in SUMMARY_FIELDS},
            "parties": [{"party": "A.P.C", "digits": 3, "words": "Four", "confidence": 0.8}],
            "notes": ""}
    ext = parse_response("S01", data, "claude_vision", "m")
    assert ext.fields["valid"].words_value == 7
    assert ext.parties[0].party == "APC"
    assert ext.parties[0].words_value == 4  # from the words, not the digits


def test_google_parser_reads_lines():
    def line(y, *words):
        return [Token(w, 0.9, x=i * 100, y=y, h=20) for i, w in enumerate(words)]
    toks = (line(100, "1.", "Number", "of", "Voters", "on", "the", "Register", "500", "Five", "Hundred")
            + line(200, "7.", "Number", "of", "Unused", "Ballot", "Papers", "400", "Four", "hundred")
            + line(300, "Total", "Used", "Ballot", "Papers", "40", "Forty")
            + line(400, "1", "APC", "20", "Twenty")
            + line(500, "2", "LP", "10", "ten"))
    fields, parties = parse_lines(group_lines(toks))
    assert fields["register"].digits == 500 and fields["register"].words_value == 500
    assert fields["unused"].digits == 400
    assert fields["used"].digits == 40
    assert [(p.party, p.digits) for p in parties] == [("APC", 20), ("LP", 10)]


def test_score_counts_wrong_but_passed(tmp_path):
    runs = tmp_path / "runs" / "t"
    runs.mkdir(parents=True)
    ext = _sheet()
    rec = {"extraction": ext.to_dict(), "validation": validate(ext).to_dict()}
    (runs / "S01.json").write_text(json.dumps(rec))
    labels = tmp_path / "labels.csv"
    with labels.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        # truth differs from the read on register: the sheet still reconciles
        w.writerow({"sheet_id": "S01", "register": "600", "valid": "35", "party_APC": "20"})
        w.writerow({"sheet_id": "S02", "register": "1", "unreadable": "1"})
    lab = load_labels(labels)
    assert list(lab) == ["S01"]
    s = score_engine(runs, lab)
    assert s["sheets_passed"] == 1
    assert s["wrong_but_passed_sheet_rate"] == 1.0
    assert s["field_accuracy"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["sheet_accuracy"] == 0.0
