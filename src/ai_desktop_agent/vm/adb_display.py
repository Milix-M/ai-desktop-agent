"""Display transport for an explicitly configured Android Debug Bridge device."""

import io
import shlex
import subprocess
import time

from PIL import Image

from ai_desktop_agent.vm.base import DisplayBackend
from ai_desktop_agent.vm.screenshot import Screenshot


class AdbDisplay(DisplayBackend):
    def __init__(self, serial: str):
        self.serial = serial
        self._connected = False
        self._native = self._view = (0, 0)
        self._cursor = (0, 0)
        self._pressed = None

    def _adb(self, *args):
        return subprocess.check_output(["adb", "-s", self.serial, *args], timeout=15)

    @property
    def is_connected(self):
        return self._connected

    def connect(self, host="", port=0, password=None):
        if ":" in self.serial and self.serial.rpartition(":")[2].isdigit():
            subprocess.run(
                ["adb", "connect", self.serial], check=True, timeout=15, capture_output=True
            )
        if self._adb("get-state").strip() != b"device":
            raise ConnectionError("Android device is unavailable")
        self.capture_raw()
        self._connected = True

    def disconnect(self):
        self._connected = False
        self._pressed = None

    def capture_raw(self):
        data = self._adb("exec-out", "screencap", "-p")
        with Image.open(io.BytesIO(data)) as image:
            self._native = image.size
            image.thumbnail((640, 640), Image.Resampling.LANCZOS)
            self._view = image.size
            buf = io.BytesIO()
            image.save(buf, format="PNG")
        return Screenshot(buf.getvalue(), *self._view, time.time())

    def capture_screen(self):
        return self.capture_raw().with_overlay(*self._cursor)

    def capture_region(self, x, y, width, height):
        return self.capture_raw().crop(x, y, width, height)

    def mouse_move(self, x, y):
        w, h = self._view
        if not (0 <= x < w and 0 <= y < h):
            raise ValueError("Point outside captured display")
        self._cursor = x, y

    def _point(self):
        return tuple(
            str(int(x * pixels / size))
            for x, pixels, size in zip(self._cursor, self._native, self._view, strict=True)
        )

    def mouse_down(self, button=1):
        if button != 1:
            raise ValueError("Only touch input is supported")
        self._pressed = self._point()

    def mouse_up(self, button=1):
        if self._pressed is None:
            return
        start, self._pressed = self._pressed, None
        end = self._point()
        if start == end:
            self._adb("shell", "input", "tap", *end)
        else:
            self._adb("shell", "input", "swipe", *start, *end, "350")

    def mouse_drag(self, start_x, start_y, end_x, end_y, button=1):
        if button != 1:
            raise ValueError("Only touch input is supported")
        self.mouse_move(start_x, start_y)
        start = self._point()
        self.mouse_move(end_x, end_y)
        self._adb("shell", "input", "swipe", *start, *self._point(), "350")

    def wake_android(self):
        self.key_press("wakeup")

    def mouse_scroll(self, direction, amount):
        w, h = self._view
        distance = min(h // 2, max(1, amount) * max(1, h // 8))
        if direction not in ("up", "down"):
            raise ValueError("Unsupported scroll direction")
        start = (h + distance) // 2 if direction == "down" else (h - distance) // 2
        self.mouse_drag(w // 2, start, w // 2, h - start)

    def key_press(self, key):
        aliases = {"esc": "BACK", "escape": "BACK", "backspace": "DEL", "return": "ENTER"}
        name = aliases.get(key.lower(), key.upper())
        if not name.isascii() or not name.replace("_", "").isalnum():
            raise ValueError("Unsupported Android key")
        self._adb("shell", "input", "keyevent", "KEYCODE_" + name)

    def key_down(self, key):
        raise ValueError("Holding a key is unsupported on ADB")

    def key_up(self, key):
        pass

    def type_text(self, text):
        self._adb("shell", "input text " + shlex.quote(text.replace(" ", "%s")))
