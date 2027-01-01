"""Optional local CPU OCR fallback when the network is unavailable.

Supports three zero-GPU engines without making any of them a hard dependency:
  1. ``indra`` — Indra Tiny (``indra-ocr>=1.3.1``, ~975 KB, printed Latin/tables)
  2. ``rapidocr`` — RapidOCR ONNX (``rapidocr-onnxruntime``, printed + handwriting)
  3. ``tesseract`` — System ``tesseract`` CLI (100+ languages via TSV word boxes)

Select a specific engine or disable offline fallback via ``KCIRCLE_OFFLINE_OCR``
(``auto`` | ``indra`` | ``rapidocr`` | ``tesseract`` | ``off``).
Set ``KCIRCLE_OFFLINE_OCR_FIRST=1`` to prefer local OCR for instant overlay text
selection before contacting Google Lens.
"""

from __future__ import annotations

import csv
import importlib.util
import io
import os
import shutil
import subprocess
import threading
from typing import TYPE_CHECKING

from . import config

if TYPE_CHECKING:
    from .lens import TextWord

OFFLINE_OCR_ENGINES = ("auto", "indra", "rapidocr", "tesseract", "off")
_DEFAULT_ORDER = ("indra", "rapidocr", "tesseract")

_MODEL_LOCK = threading.Lock()
_INDRA_CONV = None
_RAPID_ENGINE = None


def _image_size(img_path: str) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(img_path) as im:
            return max(1, im.width), max(1, im.height)
    except Exception:  # noqa: BLE001
        return 1, 1


def detect_offline_ocr_engines() -> list[str]:
    """Return available local OCR engines in priority order."""
    found: list[str] = []
    if importlib.util.find_spec("indra_ocr") is not None:
        found.append("indra")
    if (
        importlib.util.find_spec("rapidocr_onnxruntime") is not None
        or importlib.util.find_spec("rapidocr") is not None
    ):
        found.append("rapidocr")
    if shutil.which("tesseract"):
        found.append("tesseract")
    return found


def _split_line_to_words(
    text: str,
    bbox: tuple[float, float, float, float],
    img_size: tuple[int, int],
) -> list[TextWord]:
    """Split a line bounding box into proportional word-level TextWord boxes."""
    from .lens import TextWord

    cleaned = " ".join((text or "").split())
    if not cleaned:
        return []
    iw, ih = max(1, img_size[0]), max(1, img_size[1])
    x1, y1, x2, y2 = (float(v) for v in bbox)
    if x2 > 1.5 or y2 > 1.5:
        x1, x2 = x1 / iw, x2 / iw
        y1, y2 = y1 / ih, y2 / ih
    x1, x2 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, x2))
    y1, y2 = max(0.0, min(1.0, y1)), max(0.0, min(1.0, y2))
    if x2 <= x1 or y2 <= y1:
        return []

    tokens = cleaned.split(" ")
    total_chars = max(1, len(cleaned))
    line_w = x2 - x1
    cursor = 0
    out: list[TextWord] = []
    for i, tok in enumerate(tokens):
        start_f = cursor / total_chars
        end_f = (cursor + len(tok)) / total_chars
        wx1 = x1 + start_f * line_w
        wx2 = x1 + end_f * line_w
        if wx2 > wx1:
            sep = "\n" if i == len(tokens) - 1 else " "
            out.append(TextWord(text=tok, separator=sep, rect=(wx1, y1, wx2, y2)))
        cursor += len(tok) + 1
    return out


def _bbox_from_any(raw_box) -> tuple[float, float, float, float] | None:
    """Normalise [x1, y1, x2, y2] or 4-point polygon into (x1, y1, x2, y2)."""
    if raw_box is None:
        return None
    if isinstance(raw_box, (list, tuple)):
        if len(raw_box) == 4 and all(
            isinstance(v, (int, float)) for v in raw_box
        ):
            x1, y1, x2, y2 = (float(v) for v in raw_box)
            return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
        pts = [
            p
            for p in raw_box
            if isinstance(p, (list, tuple)) and len(p) >= 2
        ]
        if pts:
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            return (min(xs), min(ys), max(xs), max(ys))
    return None


def _run_indra(
    img_path: str, img_size: tuple[int, int]
) -> tuple[str, list[TextWord]]:
    """Run Indra Tiny (CPU-only, ~975 KB) on an image path."""
    global _INDRA_CONV
    import indra_ocr  # type: ignore[import-not-found]

    variant = (os.environ.get("KCIRCLE_INDRA_VARIANT") or "tiny").strip()
    try:
        threads = max(1, int(os.environ.get("KCIRCLE_INDRA_THREADS") or "2"))
    except ValueError:
        threads = 2

    with _MODEL_LOCK:
        if _INDRA_CONV is None:
            try:
                _INDRA_CONV = indra_ocr.load(variant=variant, threads=threads)
            except TypeError:
                _INDRA_CONV = indra_ocr.load(threads=threads)
        conv = _INDRA_CONV

    texts: list[str] = []
    words: list[TextWord] = []
    for _, page in conv.convert(img_path):
        page_text = (
            getattr(page, "text", None)
            or getattr(page, "markdown", None)
            or ""
        ).strip()
        if page_text:
            texts.append(page_text)
        for line in getattr(page, "lines", None) or []:
            ltxt = (getattr(line, "text", "") or "").strip()
            lbox = _bbox_from_any(
                getattr(line, "box", None) or getattr(line, "bbox", None)
            )
            if ltxt and lbox:
                words.extend(_split_line_to_words(ltxt, lbox, img_size))
        if not words:
            for blk in getattr(page, "blocks", None) or []:
                if not isinstance(blk, dict):
                    continue
                btxt = str(blk.get("text") or "").strip()
                bbox = _bbox_from_any(blk.get("bbox") or blk.get("box"))
                if btxt and bbox:
                    words.extend(_split_line_to_words(btxt, bbox, img_size))
    full_text = "\n".join(texts).strip()
    if not full_text and words:
        full_text = " ".join(w.text for w in words)
    return full_text, words


def _run_rapidocr(
    img_path: str, img_size: tuple[int, int]
) -> tuple[str, list[TextWord]]:
    """Run RapidOCR ONNX (printed + handwriting) on an image path."""
    global _RAPID_ENGINE
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    except ImportError:
        from rapidocr import RapidOCR  # type: ignore[import-not-found]

    with _MODEL_LOCK:
        if _RAPID_ENGINE is None:
            _RAPID_ENGINE = RapidOCR()
        engine = _RAPID_ENGINE

    res = engine(img_path)
    items = res[0] if isinstance(res, tuple) else getattr(res, "boxes", res)
    texts: list[str] = []
    words: list[TextWord] = []
    if isinstance(items, (list, tuple)):
        for entry in items:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            bbox = _bbox_from_any(entry[0])
            ltxt = str(entry[1] or "").strip()
            if not ltxt:
                continue
            texts.append(ltxt)
            if bbox:
                words.extend(_split_line_to_words(ltxt, bbox, img_size))
    return "\n".join(texts).strip(), words


def _parse_tesseract_tsv(
    tsv_text: str, img_size: tuple[int, int]
) -> tuple[str, list[TextWord]]:
    """Parse ``tesseract ... tsv`` output into full text and exact word boxes."""
    from .lens import TextWord

    iw, ih = max(1, img_size[0]), max(1, img_size[1])
    words: list[TextWord] = []
    lines_map: dict[tuple[str, str, str], list[str]] = {}
    reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
    for row in reader:
        txt = (row.get("text") or "").strip()
        if not txt:
            continue
        try:
            left = float(row["left"])
            top = float(row["top"])
            width = float(row["width"])
            height = float(row["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if width <= 0 or height <= 0:
            continue
        x1 = max(0.0, min(1.0, left / iw))
        y1 = max(0.0, min(1.0, top / ih))
        x2 = max(0.0, min(1.0, (left + width) / iw))
        y2 = max(0.0, min(1.0, (top + height) / ih))
        if x2 <= x1 or y2 <= y1:
            continue
        key = (
            row.get("block_num") or "0",
            row.get("par_num") or "0",
            row.get("line_num") or "0",
        )
        lines_map.setdefault(key, []).append(txt)
        words.append(TextWord(text=txt, separator=" ", rect=(x1, y1, x2, y2)))
    full_text = "\n".join(" ".join(toks) for toks in lines_map.values()).strip()
    return full_text, words


def _run_tesseract(
    img_path: str, img_size: tuple[int, int]
) -> tuple[str, list[TextWord]]:
    """Run system ``tesseract`` CLI in TSV mode for word-level boxes."""
    exe = shutil.which("tesseract")
    if not exe:
        raise FileNotFoundError("tesseract executable not found")
    cmd = [exe, img_path, "stdout", "--oem", "1", "--psm", "3"]
    lang = (os.environ.get("KCIRCLE_TESSERACT_LANG") or "").strip()
    if lang:
        cmd.extend(["-l", lang])
    cmd.append("tsv")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"tesseract exit {proc.returncode}")
    return _parse_tesseract_tsv(proc.stdout, img_size)


_RUNNERS = {
    "indra": _run_indra,
    "rapidocr": _run_rapidocr,
    "tesseract": _run_tesseract,
}


def run_offline_ocr(
    img_path: str, preferred: str | None = None
) -> tuple[str, list[TextWord], str]:
    """Run the first working local OCR engine.

    Returns ``(full_text, word_boxes, engine_name)`` or ``("", [], "")`` when
    offline OCR is disabled or no local engine is installed/succeeds.
    """
    if not img_path or not os.path.exists(img_path):
        return "", [], ""
    choice = (
        preferred
        or os.environ.get("KCIRCLE_OFFLINE_OCR")
        or "auto"
    ).strip().lower()
    if choice in ("off", "none", "0", "false"):
        return "", [], ""

    if choice in _RUNNERS:
        candidates = [choice]
    else:
        available = set(detect_offline_ocr_engines())
        candidates = [e for e in _DEFAULT_ORDER if e in available]

    if not candidates:
        return "", [], ""

    img_size = _image_size(img_path)
    for engine in candidates:
        runner = _RUNNERS[engine]
        try:
            text, words = runner(img_path, img_size)
            if text or words:
                if config.logg:
                    config.logg.info(
                        "offline OCR (%s): %d words, %d chars",
                        engine,
                        len(words),
                        len(text),
                    )
                return text, words, engine
        except Exception as exc:  # noqa: BLE001
            if config.logg:
                config.logg.debug("offline OCR %s failed: %s", engine, exc)
    return "", [], ""
