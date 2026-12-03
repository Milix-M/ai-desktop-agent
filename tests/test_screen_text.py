import io
import shutil

import pytest
from PIL import Image, ImageDraw, ImageFont

from ai_desktop_agent.vm.screen_text import read_screen_words
from ai_desktop_agent.vm.screenshot import Screenshot


@pytest.mark.skipif(not shutil.which("tesseract"), reason="local OCR engine not installed")
def test_duplicate_button_labels_keep_their_own_positions():
    image = Image.new("RGB", (410, 245), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=24)
    for y in (65, 155):
        draw.rectangle((220, y, 350, y + 45), fill="navy")
        draw.text((245, y + 6), "Open", font=font, fill="white")
    data = io.BytesIO()
    image.save(data, format="PNG")
    screen = Screenshot(data.getvalue(), *image.size).with_overlay(255, 178)
    words = read_screen_words(screen)
    buttons = sorted((w.y, w.x) for w in words if w.text == "Open")
    assert all(w.on_panel for w in words if w.text == "Open")
    assert len(buttons) == 2
    assert all(220 <= x <= 350 for _, x in buttons)
    assert 65 <= buttons[0][0] <= 110 and 155 <= buttons[1][0] <= 200


@pytest.mark.skipif(not shutil.which("tesseract"), reason="local OCR engine not installed")
async def test_review_two_records_through_session(tmp_path):
    """Run perception, grounding, input dispatch and completion with a scripted model transport."""
    import re
    from unittest.mock import AsyncMock

    from ai_desktop_agent.agent.llm.openai_compat_provider import OpenAICompatProvider
    from ai_desktop_agent.server.session import TaskSession
    from ai_desktop_agent.server.store import TaskStore
    from ai_desktop_agent.vm.fake import FakeDisplayBackend

    class Worklist(FakeDisplayBackend):
        detail = False
        reviewed = 0

        def capture_screen(self, *, with_overlay=True):
            image = Image.new("RGB", (410, 245), "white")
            draw = ImageDraw.Draw(image)
            font = ImageFont.load_default(size=24)
            if self.detail:
                draw.text((24, 45), "Review", font=font, fill="black")
            else:
                draw.text((20, 5), f"{self.reviewed}/2", font=font, fill="black")
                for top, title in [(65, "Archived"), (155, "Pending")]:
                    draw.text((20, top + 6), title, font=font, fill="black")
                    draw.rectangle((220, top, 350, top + 45), fill="navy")
                    draw.text((245, top + 6), "Open", font=font, fill="white")
            stream = io.BytesIO()
            image.save(stream, format="PNG")
            frame = Screenshot(stream.getvalue(), *image.size)
            return frame.with_overlay() if with_overlay else frame

        def mouse_click(self, x=None, y=None, button=1):
            assert not self.detail and 220 <= x <= 350 and 155 <= y <= 200
            self.detail = True
            super().mouse_click(x, y, button)

        def key_press(self, key):
            assert self.detail and key == "escape"
            self.detail = False
            self.reviewed += 1

    display = Worklist()
    provider = OpenAICompatProvider(api_key="test-key")

    async def reply(prompt, schema, **kwargs):
        if schema["name"] == "action_decision":
            words = re.findall(r"^(\d+): \((\d+),(\d+)\) (.+)$", prompt, re.M)
            if any(word == "Review" for _, _, _, word in words):
                return {"action_type": "key_press", "params": {"key": "escape"}}
            if any(word == "2/2" for _, _, _, word in words):
                return {"action_type": "subtask_complete", "params": {"summary": "2/2"}}
            row_y = next(int(y) for _, _, y, word in words if word == "Pending")
            button = next(
                int(i)
                for i, _, y, word in words
                if word.removesuffix(" [button-like]") == "Open" and abs(int(y) - row_y) < 10
            )
            return {"action_type": "click_word", "params": {"id": button}, "confidence": 1.0}
        if schema["name"] == "verify_result":
            return {
                "success": display.reviewed == 2 and not display.detail,
                "reasoning": "read worklist",
                "evidence": "2/2",
            }
        return {
            "intent": "review",
            "subtasks": [
                {"id": "review", "description": "Review pending", "expected_outcome": "2/2"}
            ],
        }

    provider._call = AsyncMock(side_effect=reply)
    session = TaskSession(llm=provider, display=display, store=TaskStore(tmp_path), decision=None)
    try:
        assert await session.run("Review both pending records. Skip archived records.")
        assert len(display.clicks) == display.reviewed == 2
    finally:
        await session.aclose()
