"""Engine registry. Add an engine by subclassing Engine and listing it here."""
from app.ocr_eval.engines.base import Engine, SheetImages
from app.ocr_eval.engines.claude_vision import ClaudeVisionEngine
from app.ocr_eval.engines.google_vision import GoogleVisionEngine

ENGINES: dict[str, type[Engine]] = {
    ClaudeVisionEngine.name: ClaudeVisionEngine,
    GoogleVisionEngine.name: GoogleVisionEngine,
}

__all__ = ["ENGINES", "Engine", "SheetImages"]
