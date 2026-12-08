"""What the mice look like on their page: the picture or drawing and the boxes of their buttons
(controls.DeviceArt), laid out like NGENUITY's device preview (see docs/devices/mice.md).

One canvas for every mouse, 800 x 530 units: the mouse in the middle, at its picture's own size, and the
boxes at the sides, 180 x 56. The leaders leave the boxes level, bend at about 45 degrees and end on the
button. NGENUITY's Haste 2 Wireless layout was the guide for the proportions; the points are our own.
Left click is left out (it is never remapped, as in NGENUITY); the DPI button is shown, but it belongs to
the firmware, so it can't be picked.
"""
from __future__ import annotations

from ..controls import ButtonLabel, DeviceArt

CANVAS = (800, 530)
BOX_W, BOX_H = 180, 56
LEFT, RIGHT = 0, CANVAS[0] - BOX_W  # x of the boxes on each side
ROWS = (29, 182, 309)  # y of the box rows: the top one only on the right


def _left(button: str, text: str, row: int, end: tuple[float, float]) -> ButtonLabel:
    """A box on the left; its leader runs right, then up to the button at 45 degrees."""
    y = ROWS[row] + BOX_H / 2
    return ButtonLabel(button, text, (LEFT, ROWS[row], BOX_W, BOX_H), (LEFT + BOX_W, y),
                       (end[0] - abs(y - end[1]), y), end)


def _right(button: str, text: str, row: int, end: tuple[float, float]) -> ButtonLabel:
    """A box on the right; its leader runs left, then on to the button at 45 degrees."""
    y = ROWS[row] + BOX_H / 2
    return ButtonLabel(button, text, (RIGHT, ROWS[row], BOX_W, BOX_H), (RIGHT, y),
                       (end[0] + abs(y - end[1]), y), end)


# Pulsefire Haste Wireless: a photo, 288 x 526, its wheel's LED made see-through (alpha = how much of the
# LED's red each pixel had) so the colour drawn under it shows. DPI button behind the wheel.
_HX, _HY = 256, 2  # where the photo sits
HASTE_WIRELESS = DeviceArt(
    canvas=CANVAS,
    art="pulsefire-haste-wireless.png",
    art_rect=(_HX, _HY, 288, 526),
    leds=((_HX + 122, _HY + 62, 42, 77),),  # the wheel
    labels=(
        _left("forward", "MOUSE 5", 1, (_HX + 12, _HY + 184)),
        _left("back", "MOUSE 4", 2, (_HX + 11, _HY + 298)),
        _right("right", "MOUSE RIGHT", 0, (_HX + 212, _HY + 110)),
        _right("middle", "MOUSE MIDDLE", 1, (_HX + 143, _HY + 98)),
        _right("dpi", "DPI", 2, (_HX + 143, _HY + 195)),
    ),
)

# Pulsefire Dart: our own drawing (gui/art.py dart), 300 x 526. LEDs in the wheel and the palm logo.
_DX, _DY = 250, 2
DART = DeviceArt(
    canvas=CANVAS,
    art="dart",
    art_rect=(_DX, _DY, 300, 526),
    leds=((_DX + 136, _DY + 58, 28, 78), (_DX + 112, _DY + 408, 76, 16)),  # wheel, logo
    labels=(
        _left("forward", "MOUSE 5", 1, (_DX + 40, _DY + 182)),
        _left("back", "MOUSE 4", 2, (_DX + 40, _DY + 255)),
        _right("right", "MOUSE RIGHT", 0, (_DX + 222, _DY + 110)),
        _right("middle", "MOUSE MIDDLE", 1, (_DX + 150, _DY + 97)),
        _right("dpi", "DPI", 2, (_DX + 150, _DY + 168)),
    ),
)
