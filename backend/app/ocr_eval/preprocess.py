"""
EC8A image preprocessing: orientation fix, deskew, party-table crop, quality score.

    python -m app.ocr_eval.preprocess            # all sheets in the manifest
    python -m app.ocr_eval.preprocess --limit 10

Writes <eval_dir>/prep/<sheet_id>/{page.jpg, table.jpg?, prep.json}. Cached:
a sheet whose prep.json exists is not processed again unless --force.

All thresholds are heuristics, tuned by eye on IReV sheets. The flags are meant
to route a sheet to a person, not to prove anything about it.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import pytesseract
from PIL import Image

from app.ocr import pdf_converter
from app.ocr_eval import eval_dir

Image.MAX_IMAGE_PIXELS = 120_000_000  # phone photos wrapped in PDFs can be large

# settings.tesseract_cmd is the Docker path (/usr/bin/tesseract); importing
# app.ocr points pytesseract at it. Fall back to the tesseract on PATH when
# that path does not exist here (e.g. Homebrew on macOS).
if not os.path.isfile(pytesseract.pytesseract.tesseract_cmd or ""):
    pytesseract.pytesseract.tesseract_cmd = shutil.which("tesseract") or "tesseract"

# --- thresholds (heuristic) -------------------------------------------------
BLUR_LAPLACIAN_MIN = 60.0      # variance of Laplacian at 1600 px wide; below = blurry
LOW_CONTRAST_STD = 35.0        # grey-level std; below = washed out
LOW_RES_SHORT_SIDE = 1000      # source pixels; below = too small to read digits reliably
# FFT off-axis peak / median energy. Meant to catch photos of a monitor, but on
# the 60 IReV sheets ordinary paper photos scored 11-140 (ruled forms are
# periodic too) and none was a monitor photo, so there is nothing to set a
# threshold from. Reported in metrics only until a labelled example exists.
MOIRE_PEAK_RATIO = float("inf")
# Screenshots are rendered pixels: large runs of exactly constant colour that a
# camera sensor never produces, usually at a phone screen's tall aspect ratio.
SCREENSHOT_FLAT_FRAC = 0.18    # share of 8x8 blocks with zero variance (not clipped white/black)
SCREENSHOT_FLAT_FRAC_TALL = 0.03
PHONE_ASPECT = 1.75            # height / width of a phone screen capture
MIN_EMBEDDED_PIXELS = 1_000_000
MAX_DESKEW_DEG = 10.0


@dataclass
class PrepResult:
    sheet_id: str
    source_size: tuple[int, int] = (0, 0)
    load_method: str = ""                     # pdf_embedded_image | pdf_render | image
    rotation_applied: int = 0                 # degrees clockwise applied to upright the page
    orientation_method: str = ""              # "form_words" | "lines_only" | "none"
    orientation_confidence: Optional[float] = None
    deskew_deg: float = 0.0
    table_bbox: Optional[tuple[int, int, int, int]] = None  # x, y, w, h on page.jpg
    metrics: dict = field(default_factory=dict)
    quality_score: float = 0.0                # 0 (unusable) .. 1 (clean scan)
    flags: list[str] = field(default_factory=list)
    page_path: str = ""
    table_path: Optional[str] = None
    elapsed_s: float = 0.0
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _embedded_image(path: Path) -> Optional[Image.Image]:
    """The largest raster image on page 1, extracted as stored (no re-render).

    IReV PDFs are a phone photo wrapped in a page; pdfimages copies it out in
    ~0.2 s, where rendering the page with pdftoppm takes up to a minute and
    resamples it. Page /Rotate is applied so the result matches the viewer.
    """
    if not shutil.which("pdfimages"):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdfimages", "-j", "-png", "-f", "1", "-l", "1", str(path), f"{tmp}/img"],
                       check=True, capture_output=True, timeout=60)
        files = sorted(Path(tmp).iterdir(), key=lambda f: f.stat().st_size, reverse=True)
        if not files:
            return None
        img = Image.open(files[0])
        img.load()
    if img.width * img.height < MIN_EMBEDDED_PIXELS:
        return None
    info = subprocess.run(["pdfinfo", "-f", "1", "-l", "1", str(path)],
                          capture_output=True, text=True, timeout=30).stdout
    m = re.search(r"Page\s+1\s+rot:\s+(\d+)", info)
    rot = int(m.group(1)) % 360 if m else 0
    img = img.convert("RGB")
    return img.rotate(-rot, expand=True) if rot else img


def load_page(path: Path) -> tuple[Image.Image, str]:
    """Returns (page image, how it was obtained)."""
    data = path.read_bytes()
    if pdf_converter.is_pdf(data):
        try:
            img = _embedded_image(path)
            if img is not None:
                return img, "pdf_embedded_image"
        except (subprocess.SubprocessError, OSError):
            pass
        return pdf_converter.pdf_to_images(data)[0], "pdf_render"
    return Image.open(io.BytesIO(data)).convert("RGB"), "image"


def _to_gray(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L"))


def _resize_w(a: np.ndarray, width: int) -> np.ndarray:
    h, w = a.shape[:2]
    if w == width:
        return a
    return cv2.resize(a, (width, max(1, int(h * width / w))), interpolation=cv2.INTER_AREA)


# ---------------------------------------------------------------------------
# Orientation
# ---------------------------------------------------------------------------

# Printed words on every EC8A. Counting how many tesseract finds tells upright
# text from upside-down text far more reliably than tesseract's own OSD, which
# flipped upright EC8A photos in testing (handwriting and ruled lines confuse it).
FORM_WORDS = {
    "independent", "national", "electoral", "commission", "statement", "result", "poll",
    "polling", "unit", "governorship", "election", "state", "local", "government", "area",
    "registration", "number", "voters", "register", "accredited", "ballot", "papers",
    "issued", "unused", "spoiled", "rejected", "ballots", "total", "valid", "votes", "used",
    "political", "party", "scored", "figures", "words", "name", "signature", "agent",
    "presiding", "officer", "code", "form", "cast",
}
ORIENT_MIN_WORDS = 4      # fewer form words than this in every direction = unresolved
ORIENT_MARGIN = 2.0       # winner must find this many times the runner-up's words


def line_axis(gray: np.ndarray) -> tuple[str, float]:
    """'horizontal' if the long ruled lines run left-right (page upright or
    upside down), 'vertical' if they run top-bottom (sideways), else 'unknown'."""
    small = gray.copy()
    scale = 1200 / max(small.shape)
    small = cv2.resize(small, (int(small.shape[1] * scale), int(small.shape[0] * scale)),
                       interpolation=cv2.INTER_AREA)
    binary = cv2.adaptiveThreshold(small, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                   cv2.THRESH_BINARY_INV, 25, 10)
    k = max(small.shape) // 12
    h = np.count_nonzero(cv2.morphologyEx(binary, cv2.MORPH_OPEN,
                                          cv2.getStructuringElement(cv2.MORPH_RECT, (k, 1))))
    v = np.count_nonzero(cv2.morphologyEx(binary, cv2.MORPH_OPEN,
                                          cv2.getStructuringElement(cv2.MORPH_RECT, (1, k))))
    ratio = (h + 1) / (v + 1)
    if ratio >= 1.5:
        return "horizontal", ratio
    if ratio <= 1 / 1.5:
        return "vertical", ratio
    return "unknown", ratio


def form_word_count(img: Image.Image) -> int:
    small = img.convert("L")
    small.thumbnail((2200, 2200))
    data = pytesseract.image_to_data(small, config="--psm 11", output_type=pytesseract.Output.DICT)
    return sum(1 for w, c in zip(data["text"], data["conf"])
               if float(c) > 30 and re.sub(r"[^a-z]", "", w.lower()) in FORM_WORDS)


def detect_orientation(img: Image.Image) -> tuple[int, str, Optional[float], dict]:
    """Degrees clockwise to rotate so the form is upright (0/90/180/270),
    the method, a 0..1 confidence, and the evidence."""
    axis, ratio = line_axis(np.asarray(img.convert("L")))
    candidates = {"horizontal": (0, 180), "vertical": (90, 270)}.get(axis, (0, 90, 180, 270))
    counts = {c: form_word_count(img.rotate(-c, expand=True) if c else img) for c in candidates}
    if max(counts.values()) < ORIENT_MIN_WORDS and len(candidates) == 2:
        # the line axis is only a hint (column rules can outweigh row rules);
        # when it finds no text, try the other two directions too
        for c in {0, 90, 180, 270} - set(candidates):
            counts[c] = form_word_count(img.rotate(-c, expand=True) if c else img)
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    (best, n1), n2 = ranked[0], ranked[1][1]
    evidence = {"line_axis": axis, "h_v_line_ratio": round(ratio, 2),
                "form_words": {str(k): v for k, v in counts.items()}}
    conf = round(n1 / (n1 + n2), 2) if n1 + n2 else 0.0
    if n1 >= ORIENT_MIN_WORDS and n1 >= ORIENT_MARGIN * n2:
        return best, "form_words", conf, evidence
    return 0, ("lines_only" if axis == "vertical" else "none"), conf, evidence


# ---------------------------------------------------------------------------
# Deskew (projection profile: text rows are sharpest when horizontal)
# ---------------------------------------------------------------------------

def _rotate(a: np.ndarray, deg: float, border=255) -> np.ndarray:
    h, w = a.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), deg, 1.0)
    return cv2.warpAffine(a, m, (w, h), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=border)


def estimate_skew(gray: np.ndarray) -> float:
    small = _resize_w(gray, 1000)
    binary = cv2.adaptiveThreshold(small, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                   cv2.THRESH_BINARY_INV, 31, 15)

    def score(deg: float) -> float:
        return float(np.var(_rotate(binary, deg, border=0).sum(axis=1)))

    coarse = np.arange(-MAX_DESKEW_DEG, MAX_DESKEW_DEG + 0.01, 0.5)
    best = max(coarse, key=score)
    fine = np.arange(best - 0.5, best + 0.51, 0.1)
    return round(float(max(fine, key=score)), 2)


# ---------------------------------------------------------------------------
# Party table crop (ruled lines -> largest grid with many rows)
# ---------------------------------------------------------------------------

def find_table(gray: np.ndarray) -> Optional[tuple[int, int, int, int]]:
    h, w = gray.shape
    scale = 1400 / w
    small = _resize_w(gray, 1400)
    sh, sw = small.shape
    binary = cv2.adaptiveThreshold(small, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                   cv2.THRESH_BINARY_INV, 25, 10)
    horiz = cv2.morphologyEx(binary, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (sw // 12, 1)))
    vert = cv2.morphologyEx(binary, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, sh // 40)))
    grid = cv2.dilate(cv2.add(horiz, vert), np.ones((5, 5), np.uint8), iterations=2)
    contours, _ = cv2.findContours(grid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    best, best_rows = None, 0
    for c in contours:
        x, y, cw, ch = cv2.boundingRect(c)
        if cw * ch < 0.08 * sw * sh or cw < 0.4 * sw:
            continue
        # count ruled rows inside the box: the party table has ~18
        band = horiz[y:y + ch, x:x + cw]
        rows = int(np.count_nonzero(np.diff((band.sum(axis=1) > 0.3 * 255 * cw).astype(np.int8)) == 1))
        if rows > best_rows:
            best, best_rows = (x, y, cw, ch), rows
    if best is None or best_rows < 6:
        return None
    x, y, cw, ch = best
    pad = int(0.01 * sw)
    x, y = max(0, x - pad), max(0, y - pad)
    cw, ch = min(sw - x, cw + 2 * pad), min(sh - y, ch + 2 * pad)
    return tuple(int(round(v / scale)) for v in (x, y, cw, ch))


# ---------------------------------------------------------------------------
# Quality
# ---------------------------------------------------------------------------

def moire_ratio(gray: np.ndarray) -> float:
    """Strength of isolated periodic peaks in the spectrum (screen pixel grid / moiré).

    Paper scans and photos of paper have smooth spectra away from the axes;
    a phone photo of a monitor shows sharp off-axis peaks from the pixel grid.
    """
    h, w = gray.shape
    side = min(1024, h, w)
    y0, x0 = (h - side) // 2, (w - side) // 2
    patch = gray[y0:y0 + side, x0:x0 + side].astype(np.float32)
    patch -= patch.mean()
    patch *= np.outer(np.hanning(side), np.hanning(side))
    mag = np.abs(np.fft.fftshift(np.fft.fft2(patch)))
    c = side // 2
    yy, xx = np.ogrid[:side, :side]
    r = np.hypot(yy - c, xx - c)
    off_axis = (np.abs(yy - c) > 6) & (np.abs(xx - c) > 6)
    ring = off_axis & (r > side * 0.12) & (r < side * 0.48)
    vals = mag[ring]
    return float(np.percentile(vals, 99.99) / (np.median(vals) + 1e-6))


def flat_block_fraction(rgb: np.ndarray) -> float:
    """Share of 8x8 blocks whose pixels are all exactly the same colour,
    ignoring clipped white/black (an over-exposed photo has those too)."""
    h, w = rgb.shape[:2]
    h8, w8 = h // 8 * 8, w // 8 * 8
    blocks = rgb[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8, -1).astype(np.int16)
    flat = (blocks.max(axis=(1, 3)) == blocks.min(axis=(1, 3))).all(axis=-1)
    mean = blocks[:, 0, :, 0].mean(axis=-1)
    flat &= (mean > 3) & (mean < 252)
    return float(flat.mean())


def quality(gray_page: np.ndarray, source_size: tuple[int, int],
            rgb_source: Optional[np.ndarray] = None) -> tuple[dict, float, list[str]]:
    g = _resize_w(gray_page, 1600)
    lap = float(cv2.Laplacian(g, cv2.CV_64F).var())
    contrast = float(g.std())
    short = min(source_size)
    moire = moire_ratio(g)
    # dark frame around the page: screens and phone photos have it, scans rarely
    border = np.concatenate([g[:20].ravel(), g[-20:].ravel(), g[:, :20].ravel(), g[:, -20:].ravel()])
    dark_border = float((border < 60).mean())

    flat = flat_block_fraction(rgb_source) if rgb_source is not None else 0.0
    aspect = max(source_size) / max(1, min(source_size))

    metrics = {"laplacian_var": round(lap, 1), "contrast_std": round(contrast, 1),
               "source_short_side": short, "moire_ratio": round(moire, 2),
               "dark_border_frac": round(dark_border, 3), "flat_block_frac": round(flat, 4),
               "aspect": round(aspect, 2)}
    flags = []
    screenshot = flat >= SCREENSHOT_FLAT_FRAC or (aspect >= PHONE_ASPECT and flat >= SCREENSHOT_FLAT_FRAC_TALL)
    if screenshot:
        flags.append("screenshot")
    if lap < BLUR_LAPLACIAN_MIN:
        flags.append("blurry")
    if contrast < LOW_CONTRAST_STD:
        flags.append("low_contrast")
    if short < LOW_RES_SHORT_SIDE:
        flags.append("low_resolution")
    if moire > MOIRE_PEAK_RATIO:
        flags.append("screen_photo_suspected")

    s_sharp = min(1.0, lap / 300.0)
    s_contrast = min(1.0, contrast / 70.0)
    s_res = min(1.0, short / 1600.0)
    s_screen = 0.0 if screenshot or moire > MOIRE_PEAK_RATIO else 1.0
    score = 0.4 * s_sharp + 0.2 * s_contrast + 0.2 * s_res + 0.2 * s_screen
    return metrics, round(score, 3), flags


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def preprocess(sheet_id: str, src: Path, out_dir: Path) -> PrepResult:
    t0 = time.monotonic()
    res = PrepResult(sheet_id=sheet_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        img, res.load_method = load_page(src)
        res.source_size = (img.width, img.height)
        source_rgb = np.asarray(img)

        rot, method, conf, evidence = detect_orientation(img)
        res.rotation_applied, res.orientation_method, res.orientation_confidence = rot, method, conf
        res.metrics["orientation"] = evidence
        if rot in (90, 270):
            res.flags.append("sideways")
        elif rot == 180:
            res.flags.append("upside_down")
        if method == "lines_only":
            res.flags.append("sideways_unresolved")  # sideways, but which way is unclear
        elif method == "none":
            res.flags.append("orientation_unresolved")
        if rot:
            img = img.rotate(-rot, expand=True)  # PIL rotates counter-clockwise

        rgb = np.asarray(img)
        gray = _to_gray(img)
        res.deskew_deg = estimate_skew(gray)
        if abs(res.deskew_deg) >= 0.2:
            rgb = _rotate(rgb, res.deskew_deg, border=(255, 255, 255))
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        if abs(res.deskew_deg) >= 3:
            res.flags.append("skewed")

        qmetrics, res.quality_score, qflags = quality(gray, res.source_size, source_rgb)
        res.metrics.update(qmetrics)
        res.flags += qflags

        page_path = out_dir / "page.jpg"
        Image.fromarray(rgb).save(page_path, quality=92)
        res.page_path = str(page_path)

        bbox = find_table(gray)
        if bbox:
            x, y, w, h = bbox
            res.table_bbox = bbox
            table_path = out_dir / "table.jpg"
            Image.fromarray(rgb[y:y + h, x:x + w]).save(table_path, quality=92)
            res.table_path = str(table_path)
        else:
            res.flags.append("table_not_found")
    except Exception as exc:
        res.error = f"{type(exc).__name__}: {exc}"
        res.flags.append("preprocess_error")
    res.elapsed_s = round(time.monotonic() - t0, 2)
    (out_dir / "prep.json").write_text(json.dumps(asdict(res), indent=2))
    return res


def load_manifest(base: Path) -> list[dict]:
    path = base / "manifest.json"
    if not path.exists():
        raise SystemExit(f"{path} not found; run `python -m app.ocr_eval.download` first")
    return json.loads(path.read_text())["sheets"]


def get_prep(base: Path, sheet: dict, force: bool = False) -> PrepResult:
    out = base / "prep" / sheet["sheet_id"]
    cached = out / "prep.json"
    if cached.exists() and not force:
        d = json.loads(cached.read_text())
        d["source_size"] = tuple(d["source_size"])
        d["table_bbox"] = tuple(d["table_bbox"]) if d.get("table_bbox") else None
        return PrepResult(**d)
    return preprocess(sheet["sheet_id"], base / "pdfs" / sheet["file"], out)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Preprocess EC8A sheets")
    ap.add_argument("--eval-dir")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    base = eval_dir(args.eval_dir)
    sheets = load_manifest(base)[: args.limit]
    print(f"{'sheet':6} {'q':>5} {'rot':>4} {'skew':>6} {'lap':>7} {'moire':>6} table  flags")
    for s in sheets:
        r = get_prep(base, s, force=args.force)
        m = r.metrics
        print(f"{r.sheet_id:6} {r.quality_score:5.2f} {r.rotation_applied:4d} {r.deskew_deg:6.2f} "
              f"{m.get('laplacian_var', 0):7.1f} {m.get('moire_ratio', 0):6.1f} "
              f"{'yes' if r.table_bbox else 'no ':5}  {','.join(r.flags) or '-'}"
              + (f"  ERROR {r.error}" if r.error else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
