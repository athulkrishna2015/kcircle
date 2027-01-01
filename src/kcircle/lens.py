"""Cropping, barcode decoding, Google Lens worker, and upload page helpers."""

import asyncio
import base64
import io
import math
import os
import tempfile
import urllib.parse
from dataclasses import dataclass

from PyQt6.QtCore import QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QDesktopServices

from . import config, offline_ocr

# QThread objects that are still running. Keeping a reference until finished
# fires prevents "QThread: Destroyed while thread is running" aborts.
_ACTIVE_WORKERS = set()


def _composite_on(im, background=(255, 255, 255)):
    """An RGB copy of `im` with any transparency composited onto `background`.

    Opaque images (the common case) come back as a plain convert("RGB").
    """
    from PIL import Image

    if im.mode in ("RGBA", "LA") or (
        im.mode == "P" and "transparency" in im.info
    ):
        rgba = im.convert("RGBA")
        base = Image.new("RGBA", rgba.size, background + (255,))
        return Image.alpha_composite(base, rgba).convert("RGB")
    return im.convert("RGB")


def crop_region(
    shot_path: str, region: tuple, poly: list | None = None
) -> str:
    """Cut the selection out of the full screenshot.

    A lasso also gets a soft alpha mask, so what Lens sees is the circled
    subject rather than the whole bounding box.
    """
    if config._tmpdir is None:
        config._tmpdir = tempfile.mkdtemp(prefix="kcircle-")
    out = os.path.join(config._tmpdir, f"crop-{next(config._crop_seq)}.png")

    try:
        from PIL import Image, ImageDraw, ImageFilter
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("Pillow is required to crop the selection") from exc

    with Image.open(shot_path) as im:
        img = im.convert("RGBA")
    W, H = img.size

    try:
        rx1, ry1, rx2, ry2 = (float(v) for v in region)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("selection is empty") from exc
    if not all(math.isfinite(v) for v in (rx1, ry1, rx2, ry2)):
        raise RuntimeError("selection is empty")
    x1, x2 = sorted((rx1, rx2))
    y1, y2 = sorted((ry1, ry2))
    box = (
        max(0, math.floor(x1 * W)),
        max(0, math.floor(y1 * H)),
        min(W, math.ceil(x2 * W)),
        min(H, math.ceil(y2 * H)),
    )
    if box[2] - box[0] < 1 or box[3] - box[1] < 1:
        raise RuntimeError("selection is empty")
    cut = img.crop(box)

    L = config.logg.debug if config.logg else (lambda *a, **k: None)
    L(
        "crop: screen=%dx%d region=%.3f,%.3f-%.3f,%.3f -> box=%s size=%dx%d "
        "(%.0f%% of screen)",
        W,
        H,
        x1,
        y1,
        x2,
        y2,
        box,
        box[2] - box[0],
        box[3] - box[1],
        100.0 * (box[2] - box[0]) * (box[3] - box[1]) / float(W * H),
    )

    masked = False
    if poly and len(poly) >= 3:
        pts = [(int(nx * W) - box[0], int(ny * H) - box[1]) for nx, ny in poly]
        raw_mask = Image.new("L", cut.size, 0)
        ImageDraw.Draw(raw_mask).polygon(pts, fill=255)
        mask = raw_mask.filter(ImageFilter.GaussianBlur(1.2))

        bbox = mask.getbbox()
        if bbox and bbox[2] - bbox[0] > 8 and bbox[3] - bbox[1] > 8:
            cut = cut.crop(bbox)
            mask = mask.crop(bbox)
            raw_mask = raw_mask.crop(bbox)
            L("mask: %d points, trimmed to drawn area %s", len(pts), bbox)

        total = cut.size[0] * cut.size[1]
        raw_covered = sum(raw_mask.histogram()[1:])
        if total and raw_covered < total * 0.02:
            L(
                "mask covers %.1f%% - degenerate lasso; falling back to the "
                "unmasked rectangle crop",
                100.0 * raw_covered / total,
            )
        else:
            covered = sum(mask.histogram()[129:])
            L(
                "mask: %d/%d px inside (%.0f%% of the upload)",
                covered,
                total,
                100.0 * covered / float(total or 1),
            )
            if covered < total * 0.10:
                L(
                    "mask covers almost nothing - the lasso is tiny or "
                    "degenerate"
                )
            elif covered > total * 0.97:
                L(
                    "mask covers everything - this will read as a plain "
                    "rectangle"
                )

            bg = (os.environ.get("KCIRCLE_CROP_BG") or "transparent").lower()
            cut.putalpha(mask)
            masked = True
            if bg in ("white", "#fff", "solid"):
                base = Image.new("RGBA", cut.size, (255, 255, 255, 255))
                cut = Image.alpha_composite(base, cut).convert("RGB")
                L("crop: flattened onto opaque white (KCIRCLE_CROP_BG=white)")
            else:
                L("crop: transparent outside the lasso")
    elif poly is not None:
        L("mask: skipped, polygon had %d points (need 3+)", len(poly))

    if not masked and cut.mode != "RGB":
        cut = _composite_on(cut, (0, 0, 0))

    cut.save(out, "PNG")
    L("crop saved: %s (%dx%d %s)", out, cut.size[0], cut.size[1], cut.mode)
    return out


def decode_barcodes(crop_path):
    """Decode QR codes / barcodes in a crop, if zxing-cpp is installed."""
    try:
        import zxingcpp
    except Exception:  # noqa: BLE001
        return []
    try:
        from PIL import Image

        with Image.open(crop_path) as im:
            rgb = _composite_on(im, (255, 255, 255))
            found = zxingcpp.read_barcodes(rgb)
    except Exception as exc:  # noqa: BLE001
        if config.logg:
            config.logg.debug("barcode decode failed: %s", exc)
        return []

    out = []
    seen = set()
    for item in found or []:
        try:
            text = getattr(item, "text", "") or ""
            if not text:
                continue
            fmt = str(getattr(item, "format", "") or "")
        except Exception:  # noqa: BLE001
            continue
        if (fmt, text) in seen:
            continue
        seen.add((fmt, text))
        out.append((fmt, text))
        if config.logg:
            config.logg.info("barcode: %s (%d chars)", fmt, len(text))
    return out


def _as_text(value) -> str:
    """Coerce a Lens result field to text without raising."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return "\n".join(_as_text(v) for v in value)
    return str(value)


def _result_payload(barcodes, ocr, translated, labelled=True, sep="\n\n"):
    """The one clipboard payload shape: codes, then OCR, then translation."""
    ocr = _as_text(ocr).strip()
    tr = _as_text(translated).strip()
    if tr and tr.casefold() == ocr.casefold():
        tr = ""
    lines = []
    for fmt, value in barcodes or []:
        value = _as_text(value)
        if not value:
            continue
        if labelled:
            label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
            lines.append(f"[{label}]  {value}")
        else:
            lines.append(value)
    parts = []
    if lines:
        parts.append("\n".join(lines))
    if ocr:
        parts.append(ocr)
    if tr:
        parts.append(f"— translated —\n{tr}")
    return sep.join(parts)


class LensWorker(QThread):
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)
    partial = pyqtSignal(dict)

    def __init__(
        self,
        shot_path: str,
        region: tuple,
        translate_to: str | None,
        poly: list | None = None,
    ):
        super().__init__()
        self.shot_path = shot_path
        self.region = region
        self.translate_to = translate_to
        self.poly = poly
        self._crop_path = None

    def run(self):
        crop = None
        barcodes = []
        try:
            from chrome_lens_py import LensAPI

            crop = crop_region(self.shot_path, self.region, self.poly)
            self._crop_path = crop

            barcodes = decode_barcodes(crop)
            self.partial.emit({"_crop": crop, "_barcodes": barcodes})

            async def go():
                api = LensAPI(timeout=60, max_retries=2)
                try:
                    return await asyncio.wait_for(
                        api.process_image(
                            crop,
                            target_translation_language=self.translate_to,
                            output_format="full_text",
                        ),
                        timeout=120,
                    )
                finally:
                    try:
                        await asyncio.wait_for(api.aclose(), timeout=5)
                    except Exception:  # noqa: BLE001
                        pass

            r = asyncio.run(go())
            r["_crop"] = crop
            r["_barcodes"] = barcodes
            self.done.emit(r)
        except Exception as exc:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {exc}"
            if crop:
                off_text, _, off_engine = offline_ocr.run_offline_ocr(crop)
                if off_text:
                    self.done.emit({
                        "ocr_text": off_text,
                        "detected_text_language": f"offline ({off_engine})",
                        "_crop": crop,
                        "_barcodes": barcodes,
                        "_offline": True,
                        "_online_error": msg,
                    })
                    return
                self.partial.emit({
                    "_crop": crop,
                    "_barcodes": barcodes,
                    "_error": msg,
                })
            self.failed.emit(msg)


def _upload_page(crop_path: str) -> str:
    """Write a self-contained HTML page that POSTs the crop to Google Lens."""
    from PIL import Image

    try:
        with Image.open(crop_path) as im:
            img = _composite_on(im, (255, 255, 255))
            longest = max(img.size)
            if longest > 2048:
                scale = 2048 / float(longest)
                img = img.resize(
                    (
                        max(1, round(img.width * scale)),
                        max(1, round(img.height * scale)),
                    ),
                    Image.Resampling.LANCZOS,
                )
            dims = f"{img.width}x{img.height}"
            buf = io.BytesIO()
            img.save(buf, "PNG")
            raw = buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"could not prepare crop for upload: {exc}"
        ) from exc
    b64 = base64.b64encode(raw).decode()

    page = f"""<!doctype html><meta charset=utf-8>
<body style="background:#202124;color:#9aa0a6;font:13px sans-serif;
             display:flex;align-items:center;justify-content:center;height:100vh">
<div>Uploading selection to Google Lens…</div>
<form id=f method=POST enctype="multipart/form-data"
      action="https://lens.google.com/v3/upload">
  <input name=processed_image_dimensions value="{dims}">
</form>
<script>
(function(){{
  var bin = atob("{b64}");
  var arr = new Uint8Array(bin.length);
  for (var i=0;i<bin.length;i++) arr[i]=bin.charCodeAt(i);
  // The real pixel dimensions matter to Lens; byte length does not.
  var file = new File([arr], "selection.png", {{type:"image/png"}});
  var f = document.getElementById('f');
  var fi = document.createElement('input');
  fi.type='file'; fi.name='encoded_image';
  var dt = new DataTransfer(); dt.items.add(file); fi.files = dt.files;
  f.appendChild(fi);
  HTMLFormElement.prototype.submit.call(f);
}})();
</script>"""

    base, _ = os.path.splitext(crop_path)
    out = f"{base}.{next(config._upload_seq)}.upload.html"
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    return out


def _allow_local_lens_upload(page) -> None:
    """Allow the local upload document to POST to Lens, but not read files."""
    if config.QWebEngineSettings is None:
        return
    settings = page.settings()
    settings.setAttribute(
        config.QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
        True,
    )
    settings.setAttribute(
        config.QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls,
        False,
    )


if config.QWebEnginePage is not None:

    class _PopupRedirectPage(config.QWebEnginePage):
        """Ephemeral child page that hands http(s) popups to the user's browser.

        Intercepting in acceptNavigationRequest avoids fetching the page in a
        hidden Chromium tab and handles popups that briefly open about:blank
        before navigating. Parented to the creator page + bounded by a safety
        timer so abandoned popups never leak.
        """

        def __init__(self, profile, parent=None):
            super().__init__(profile, parent)
            self._handled = False
            QTimer.singleShot(10_000, self.deleteLater)

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            if not is_main_frame:
                return False
            raw = url.toString()
            if not raw or raw == "about:blank":
                return True
            if not self._handled:
                self._handled = True
                if url.scheme() in ("http", "https"):
                    QDesktopServices.openUrl(url)
                self.deleteLater()
            return False

    class _ExternalPage(config.QWebEnginePage):
        """Page that routes new-window/popup requests to the user's browser."""

        def createWindow(self, window_type):
            return _PopupRedirectPage(self.profile(), self)

else:
    _PopupRedirectPage = None
    _ExternalPage = None


@dataclass(frozen=True)
class TextWord:
    """One OCR word on the frozen screenshot, in normalised [0..1] coords."""

    text: str
    separator: str
    rect: tuple[float, float, float, float]


def google_text_search_url(query: str) -> str:
    """Build a direct Google Search URL for selected overlay text or multisearch."""
    cleaned = " ".join((query or "").split())
    return f"https://www.google.com/search?q={urllib.parse.quote_plus(cleaned)}"


def extract_text_words(
    result: dict | None, img_size: tuple[int, int] | None = None
) -> list[TextWord]:
    """Parse chrome-lens-py ``word_data`` into normalised TextWord boxes."""
    if not isinstance(result, dict):
        return []
    raw_words = result.get("word_data") or []
    iw, ih = img_size if img_size and img_size[0] > 0 and img_size[1] > 0 else (1, 1)
    words: list[TextWord] = []
    for entry in raw_words:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("word") or "").strip()
        if not text:
            continue
        geom = entry.get("geometry")
        if not isinstance(geom, dict):
            continue
        try:
            cx = float(geom["center_x"])
            cy = float(geom["center_y"])
            w = float(geom["width"])
            h = float(geom["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        coord_type = str(geom.get("coordinate_type") or "NORMALIZED").upper()
        if coord_type == "IMAGE" and iw > 1 and ih > 1:
            cx, cy, w, h = cx / iw, cy / ih, w / iw, h / ih
        x1 = max(0.0, min(1.0, cx - w / 2.0))
        y1 = max(0.0, min(1.0, cy - h / 2.0))
        x2 = max(0.0, min(1.0, cx + w / 2.0))
        y2 = max(0.0, min(1.0, cy + h / 2.0))
        if x2 <= x1 or y2 <= y1:
            continue
        sep = str(entry.get("separator") or " ")
        words.append(TextWord(text=text, separator=sep, rect=(x1, y1, x2, y2)))
    return words


class FullScreenOcrWorker(QThread):
    """Background OCR over the full frozen screenshot for instant text selection."""

    wordsReady = pyqtSignal(list)

    def __init__(self, shot_path: str):
        super().__init__()
        self.shot_path = shot_path

    def run(self):
        if not self.shot_path or not os.path.exists(self.shot_path):
            self.wordsReady.emit([])
            return
        try:
            from PIL import Image

            with Image.open(self.shot_path) as im:
                img_size = (im.width, im.height)
        except Exception:  # noqa: BLE001
            img_size = None
        prefer_offline = (
            os.environ.get("KCIRCLE_OFFLINE_OCR_FIRST") or ""
        ).strip().lower() in ("1", "true", "yes")
        if prefer_offline:
            _, off_words, _ = offline_ocr.run_offline_ocr(self.shot_path)
            if off_words:
                self.wordsReady.emit(off_words)
                return
        try:
            from chrome_lens_py import LensAPI

            async def _fetch():
                api = LensAPI(timeout=15, max_retries=1)
                try:
                    return await api.process_image(
                        self.shot_path,
                        output_format="full_text",
                    )
                finally:
                    await api.aclose()

            res = asyncio.run(_fetch())
            words = extract_text_words(res, img_size=img_size)
            if words:
                self.wordsReady.emit(words)
                return
        except Exception as exc:  # noqa: BLE001
            if config.logg:
                config.logg.debug("overlay online OCR unavailable: %s", exc)
        if not prefer_offline:
            _, off_words, _ = offline_ocr.run_offline_ocr(self.shot_path)
            if off_words:
                self.wordsReady.emit(off_words)
                return
        self.wordsReady.emit([])
