import io
from unittest.mock import Mock

import pytest
from PIL import Image

from ai_desktop_agent.vm.adb_display import AdbDisplay


def test_adb_touch_uses_captured_display_geometry(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (720, 1280)).save(buf, format="PNG")
    adb = Mock(return_value=buf.getvalue())
    display = AdbDisplay("device")
    monkeypatch.setattr(display, "_adb", adb)
    screen = display.capture_raw()
    assert (screen.width, screen.height) == (360, 640)
    display.mouse_click(120, 75)
    adb.assert_called_with("shell", "input", "tap", "240", "150")
    display.mouse_drag(120, 75, 20, 50)
    adb.assert_called_with("shell", "input", "swipe", "240", "150", "40", "100", "350")
    adb.reset_mock()
    with pytest.raises(ValueError):
        display.mouse_drag(5, 5, -1, 10)
    adb.assert_not_called()
