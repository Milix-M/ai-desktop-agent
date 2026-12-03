"""画面内の文字とタップ位置を同じフレームのピクセル座標で返す。"""

import csv
import io
import os
import subprocess
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFilter, ImageOps

from ai_desktop_agent.vm.screenshot import Screenshot


@dataclass(frozen=True)
class ScreenWord:
    text: str
    x: int
    y: int
    on_panel: bool = False


def _on_panel(gray: Image.Image, left: int, top: int, width: int, height: int) -> bool:
    """Detect a bounded, contrasting fill around text; this is only a visual hint."""
    x = left + width // 2
    for y in (top - 2, top + height + 1):
        if not (0 <= x < gray.width and 0 <= y < gray.height):
            return False
        line = gray.crop((0, y, gray.width, y + 1)).tobytes()
        fill = line[x]
        start = x
        while start > 0 and abs(line[start - 1] - fill) <= 12:
            start -= 1
        end = x + 1
        while end < len(line) and abs(line[end] - fill) <= 12:
            end += 1
        if not (0 < start <= left - 2 and left + width + 2 <= end < len(line)):
            return False
        if min(abs(line[start - 1] - fill), abs(line[end] - fill)) < 32:
            return False
    return True


def read_screen_words(screen: Screenshot) -> list[ScreenWord]:
    try:
        with Image.open(io.BytesIO(screen.content_bytes)) as image:
            if (
                image.size != (screen.width, screen.height)
                or image.width * image.height > 4_000_000
            ):
                return []
            gray = image.convert("L")
        # Suppress local backgrounds so light button labels and dark body text are both legible.
        background = gray.filter(ImageFilter.MedianFilter(5))
        contrast = ImageOps.autocontrast(ImageChops.difference(gray, background))
        buf = io.BytesIO()
        ImageOps.invert(contrast).save(buf, format="PNG")
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng+jpn", "--psm", "11", "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=3,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
    except (OSError, Image.DecompressionBombError, subprocess.TimeoutExpired):
        return []
    words = []
    if result.returncode:
        return words
    for row in csv.DictReader(
        result.stdout.decode("utf-8", "replace").splitlines(),
        delimiter="\t",
        quoting=csv.QUOTE_NONE,
    ):
        text = (row.get("text") or "").strip()
        if not text or row["level"] != "5" or float(row["conf"]) < 60:
            continue
        left, top, width, height = (int(row[k]) for k in ("left", "top", "width", "height"))
        x, y = left + width // 2, top + height // 2
        if 0 <= x < screen.width and 0 <= y < screen.height:
            words.append(ScreenWord(text[:64], x, y, _on_panel(gray, left, top, width, height)))
        if len(words) == 100:
            break
    return words
