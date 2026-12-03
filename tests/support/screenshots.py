import io

from PIL import Image, ImageDraw

from ai_desktop_agent.vm.screenshot import Screenshot


def screen(tick=0, modal=True):
    image = Image.new("RGB", (360, 640), "#bbbbbb")
    draw = ImageDraw.Draw(image)
    if modal:
        draw.rectangle((25, 80, 330, 550), fill="white")
    draw.rectangle((tick * 4, 8, tick * 4 + 4, 14), fill="black")
    data = io.BytesIO()
    image.save(data, format="PNG")
    return Screenshot(data.getvalue(), *image.size)
