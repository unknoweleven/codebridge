from __future__ import annotations

import threading
from typing import Callable, Optional


def _make_icon_image():
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (64, 64), (91, 141, 239))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 28, 54, 36], fill=(255, 255, 255))
    draw.rectangle([28, 10, 36, 54], fill=(255, 255, 255))
    return img


def start_tray(on_show: Callable[[], None], on_quit: Callable[[], None]) -> Optional[object]:
    try:
        import pystray
    except ImportError:
        return None
    try:
        image = _make_icon_image()
    except Exception:
        return None

    icon = pystray.Icon(
        "CodeBridge",
        image,
        "CodeBridge",
        pystray.Menu(
            pystray.MenuItem("Show", lambda: on_show(), default=True),
            pystray.MenuItem("Quit", lambda: on_quit()),
        ),
    )
    threading.Thread(target=icon.run, daemon=True).start()
    return icon
