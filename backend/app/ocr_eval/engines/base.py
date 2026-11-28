"""The extractor interface every engine implements."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.ocr_eval.fields import SheetExtraction


@dataclass
class SheetImages:
    """What preprocessing hands an engine for one sheet."""
    sheet_id: str
    page_path: Path                    # oriented + deskewed full page
    table_path: Optional[Path] = None  # party-table crop, when one was found


class Engine(ABC):
    name: str = "base"

    @classmethod
    def unavailable_reason(cls) -> Optional[str]:
        """None if the engine can run here, else why not (missing key, file, package)."""
        return None

    @abstractmethod
    def extract(self, images: SheetImages) -> SheetExtraction:
        """Read one sheet. Must not raise for a bad sheet: set `error` instead.
        Must fill elapsed_s and cost_usd."""
