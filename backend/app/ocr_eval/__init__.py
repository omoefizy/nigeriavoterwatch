"""
EC8A OCR evaluation harness (offline; never writes to MongoDB, never touches the chain).

Pipeline, one module per step:
    download.py   pick 60 polling units and fetch their EC8A PDFs into ~/ec8a_eval/pdfs
    preprocess.py render, fix rotation, deskew, crop the party table, score image quality
    engines/      swappable extractors (Claude vision, Google Vision) -> SheetExtraction
    validator.py  reconciliation checks -> pass / fail / needs_review with reasons
    run.py        run engines on the first N sheets, report cost and time per sheet
    labels.py     write an empty labels.csv for a person to fill in
    score.py      score each engine against the filled-in labels

Everything lives under the eval directory (default ~/ec8a_eval, override with
--eval-dir or EC8A_EVAL_DIR), outside the repository.
"""
import os
from pathlib import Path

DEFAULT_ELECTION_ID = "6407dc6cce35006e9216e6e4"  # Lagos Governorship 2023-03-18


def eval_dir(override: str | None = None) -> Path:
    return Path(override or os.environ.get("EC8A_EVAL_DIR") or Path.home() / "ec8a_eval").expanduser()
