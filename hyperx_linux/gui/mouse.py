"""A mouse on its page as NGENUITY shows it: the picture of the mouse, with a box for each button at the
sides, joined to the button by a leader line. The layout is the driver's (controls.DeviceArt); the
drawing rules are NGENUITY's KeysPreviewControl's:

- the canvas is fitted into the space less a margin, centred, with one scale for x and y;
- drawn in order: the LED areas (lit in the mouse's colour), the picture, the leaders, the boxes;
- a leader runs from the box to a corner and on to a dot on the button, with a small rounded bend; a
  3 px shadow under a 1 px line, a dot of radius 3.5 over a shadow of 4.5;
- a box is a rounded rectangle (radius 6) with a 1 px border and a translucent fill, its text centred.

MousePreview is the widget: on the Buttons tab ("select" mode) a click on a box picks that button and
draws its box empty until a new action is chosen for it; a remapped button's box shows its action. The
LED areas follow the mouse's colour and brightness.
"""
from __future__ import annotations

import functools
import os
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Graphene, Gtk, Pango, PangoCairo  # noqa: E402

from .. import controls as C  # noqa: E402
from ..i18n import _  # noqa: E402
from . import art, theme  # noqa: E402
from .widgets import action_label  # noqa: E402

ART_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "art")
SHADOW = (0, 0, 0, 0.4)  # #66000000
LINE = (0.502, 0.502, 0.502)  # Gray
DOT = (1, 1, 1)
DOT_MARKED = (0.937, 0.937, 0.937)  # #EFEFEF, a dot with an outline: selected or not available
DISABLED = (1, 0, 0)  # the line of a disabled button
LED_RADIUS, BOX_RADIUS = 6, 6
GLOW = 0.16  # alpha of the light behind the mouse
ACCENT = (0.208, 0.518, 0.894)  # libadwaita's default accent, when the system's isn't known
# NGENUITY's mouse colours per box state: (fill, border) as RGBA, for the dark and the light theme
BOX_COLORS = {
    True: {
        "default": ((0, 0, 0, 0.40), (1, 1, 1, 0.40)),
        "hover": ((0, 0, 0, 0.60), (1, 1, 1, 0.80)),
        "selected": ((0, 0, 0, 0.60), (1, 1, 1, 0.80)),
        "inaccessible": ((0.157, 0.157, 0.157, 1), (1, 1, 1, 0.20)),
    },
    False: {
        "default": ((1, 1, 1, 0.60), (0, 0, 0, 0.10)),
        "hover": ((1, 1, 1, 0.80), (0, 0, 0, 0.30)),
        "selected": ((1, 1, 1, 0.60), (0, 0, 0, 0.80)),
        "inaccessible": ((0.753, 0.753, 0.753, 1), (0, 0, 0, 0.20)),
    },
}
TEXT = {True: (0.976, 0.976, 0.973), False: (0.208, 0.208, 0.208)}


@functools.lru_cache(maxsize=8)
def picture(name: str):
    """A picture of hyperx_linux/data/art as a cairo surface; None if it can't be read."""
    import cairo
    try:
        return cairo.ImageSurface.create_from_png(os.path.join(ART_DIR, name))
    except (OSError, cairo.Error):
        return None


def _round_rect(cr, x, y, w, h, r) -> None:
    art._round_rect(cr, x, y, w, h, r)


def render(cr, a: C.DeviceArt, width: float, height: float, *, led=None, texts=None, states=None,
           dark: bool = True, accent=ACCENT) -> None:
    """Draw `a` fitted into width x height. led: (r, g, b) 0-1 for the LED areas, None: not lit.
    texts: {button: text} instead of a label's own; states: {button: "hover", "selected", "inaccessible"
    or "disabled"}, the rest are "default"."""
    scale, ox, oy = a.fit(width, height)
    if scale <= 0:
        return
    texts, states = texts or {}, states or {}

    def pt(p):
        return ox + p[0] * scale, oy + p[1] * scale

    cr.save()
    # a soft light behind the mouse, in its colour: a black mouse on the dark page would blend in
    x, y, w, h = a.art_rect
    art._glow(cr, ox + (x + w / 2) * scale, oy + (y + h / 2) * scale, h * 0.62 * scale,
              led if led is not None else (1, 1, 1), GLOW if led is not None else GLOW / 2)
    if led is not None:  # under the picture: it shows where the picture lets it through
        cr.set_source_rgb(*led)
        for x, y, w, h in a.leds:
            _round_rect(cr, ox + x * scale, oy + y * scale, w * scale, h * scale, LED_RADIUS)
            cr.fill()
    _draw_art(cr, a, scale, ox, oy)
    for label in a.labels:
        _leader(cr, [pt(p) for p in C.leader_points(label)], states.get(label.button, "default"), accent)
    for label in a.labels:
        x, y, w, h = label.box
        _box(cr, ox + x * scale, oy + y * scale, w * scale, h * scale, texts.get(label.button, label.text),
             states.get(label.button, "default"), dark, accent)
    cr.restore()


def _draw_art(cr, a: C.DeviceArt, scale: float, ox: float, oy: float) -> None:
    import cairo
    x, y, w, h = a.art_rect
    cr.save()
    cr.translate(ox + x * scale, oy + y * scale)
    if a.art.endswith(".png"):
        surface = picture(a.art)
        if surface is not None:
            cr.scale(w * scale / surface.get_width(), h * scale / surface.get_height())
            cr.set_source_surface(surface, 0, 0)
            cr.get_source().set_filter(cairo.FILTER_GOOD)
            cr.paint()
    elif a.art in art.DRAWINGS:
        cr.scale(scale, scale)
        art.DRAWINGS[a.art](cr, [(lx - x, ly - y, lw, lh) for lx, ly, lw, lh in a.leds])
    cr.restore()


def _leader(cr, points, state: str, accent) -> None:
    import cairo
    start, a, corner, b, end = points
    cr.new_path()
    cr.move_to(*start)
    cr.line_to(*a)
    # the quadratic curve a -> b around the corner, as a cubic
    c1 = (a[0] + (corner[0] - a[0]) * 2 / 3, a[1] + (corner[1] - a[1]) * 2 / 3)
    c2 = (b[0] + (corner[0] - b[0]) * 2 / 3, b[1] + (corner[1] - b[1]) * 2 / 3)
    cr.curve_to(*c1, *c2, *b)
    cr.line_to(*end)
    path = cr.copy_path()
    cr.set_line_cap(cairo.LINE_CAP_BUTT)
    cr.set_line_join(cairo.LINE_JOIN_BEVEL)
    cr.set_source_rgba(*SHADOW)
    cr.set_line_width(3)
    cr.stroke()
    cr.arc(end[0], end[1], 4.5, 0, 6.2832)
    cr.fill()
    line = accent if state == "selected" else DISABLED if state == "disabled" else LINE
    cr.append_path(path)
    cr.set_source_rgb(*line)
    cr.set_line_width(1)
    cr.stroke()
    cr.arc(end[0], end[1], 3.5, 0, 6.2832)
    if state in ("selected", "disabled", "inaccessible"):
        cr.set_source_rgb(*DOT_MARKED)
        cr.fill_preserve()
        cr.set_source_rgb(*line)
        cr.stroke()
    else:
        cr.set_source_rgb(*DOT)
        cr.fill()


def _box(cr, x, y, w, h, text: str, state: str, dark: bool, accent) -> None:
    colors = BOX_COLORS[dark]
    fill, border = colors.get(state, colors["default"])
    x, y, w, h = x - 1, y - 1, w + 2, h + 2  # NGENUITY grows the box by a pixel
    _round_rect(cr, x + 0.5, y + 0.5, w - 1, h - 1, BOX_RADIUS)
    cr.set_source_rgba(*fill)
    cr.fill_preserve()
    cr.set_source_rgba(*border)
    cr.set_line_width(1)
    cr.stroke()
    if state == "selected":
        _round_rect(cr, x - 1.5, y - 1.5, w + 3, h + 3, BOX_RADIUS + 1.5)
        cr.set_source_rgb(*accent)
        cr.set_line_width(2)
        cr.stroke()
    ink = TEXT[dark]
    _text(cr, x, y, w, h, text, (*ink, 0.45 if state == "inaccessible" else 1))


def _text(cr, x, y, w, h, text: str, rgba) -> None:
    """Centred lines in the app's typeface, smaller if they don't fit, cut short if still too long."""
    import cairo
    options = cairo.FontOptions()  # grey antialiasing: subpixel colours fringe on a see-through surface
    options.set_antialias(cairo.ANTIALIAS_GRAY)
    cr.set_font_options(options)
    layout = PangoCairo.create_layout(cr)
    PangoCairo.context_set_font_options(layout.get_context(), options)
    layout.context_changed()
    layout.set_alignment(Pango.Alignment.CENTER)
    layout.set_text(text, -1)
    font = Pango.FontDescription.from_string(theme.FONT)
    size = max(9.0, min(15.0, h * 0.31))
    font.set_absolute_size(size * Pango.SCALE)
    layout.set_font_description(font)
    room = w - 12
    tw, th = layout.get_pixel_size()
    if tw > room:
        size = max(8.0, size * room / tw)
        font.set_absolute_size(size * Pango.SCALE)
        layout.set_font_description(font)
        layout.set_width(int(room * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        tw, th = layout.get_pixel_size()
    layout.set_width(int(room * Pango.SCALE))
    cr.set_source_rgba(*rgba)
    cr.move_to(x + 6, y + (h - th) / 2)
    PangoCairo.show_layout(cr, layout)


# --------------------------------------------------------------------- widget
UNLIT = art.ACCENT  # the wheel's colour until the mouse reports one: the photo's red
DPI_TIP = "The mouse's DPI button: it changes the DPI stage itself, the app can't give it another action"


def assigned_text(action: str) -> str:
    """A ButtonMap action as the box shows it."""
    if action.startswith("run:"):
        return _("Run: {}").format(action[4:].strip())
    try:
        return action_label(action)
    except (ValueError, KeyError):
        return action


class MousePreview(Gtk.Widget):
    """The mouse and its labelled buttons. Modes: "view" (boxes only show), "select" (a click on a box
    of `pickable` picks it and empties its box until fill(); on_select gets the button id, or None when a
    click lets it go)."""

    def __init__(self, a: C.DeviceArt, natural_width: int = 760, max_height: int = 430):
        super().__init__(hexpand=True, focusable=False, has_tooltip=True)
        self.art = a
        self.natural_width, self.max_height = natural_width, max_height
        self.mode = "view"
        self.pickable: set[str] = set()
        self.names: dict[str, str] = {}  # button id -> what the app calls it, for the tooltips
        self.actions: dict[str, str] = {}  # ButtonMap value
        self.selected: str | None = None
        self.blank: str | None = None  # the selected button, its box drawn empty while it waits for an action
        self.hover: str | None = None
        self.color: tuple[int, int, int] | None = None
        self.brightness: int | None = None
        self.on_select: list[Callable[[str | None], None]] = []
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: self._hover_at(x, y))
        motion.connect("leave", lambda _c: self._hover_at(-1, -1))
        self.add_controller(motion)
        click = Gtk.GestureClick()
        click.connect("released", lambda _g, _n, x, y: self._click_at(x, y))
        self.add_controller(click)
        self.connect("query-tooltip", self._tooltip)

    # ------------------------------------------------------------- content
    def set_mode(self, mode: str) -> None:
        self.mode = mode
        if mode != "select" and self.selected is not None:
            self.select(None)  # listeners let it go too
        self._hover_at(-1, -1)
        self.queue_draw()

    def select(self, button: str | None, notify: bool = True) -> None:
        if button is not None and (self.mode != "select" or button not in self.pickable):
            return
        self.selected = button
        self.blank = button
        self.queue_draw()
        if notify:
            for fn in self.on_select:
                fn(button)

    def fill(self) -> None:
        """A new action was chosen for the selected button: its box shows what the button does again."""
        self.blank = None
        self.queue_draw()

    def set_actions(self, value) -> None:
        self.actions = dict(value or {})
        self.queue_draw()

    def set_color(self, value) -> None:
        self.color = tuple(value) if value is not None else None
        self.queue_draw()

    def set_brightness(self, value) -> None:
        self.brightness = value
        self.queue_draw()

    def led(self) -> tuple[float, float, float] | None:
        """The LED areas' colour: the mouse's, dimmed with its brightness (some light kept so the colour
        stays visible); None when the light is off."""
        if self.brightness is not None and self.brightness <= 0:
            return None
        rgb = tuple(c / 255 for c in self.color) if self.color is not None else UNLIT
        k = 1.0 if self.brightness is None else 0.3 + 0.7 * min(100, self.brightness) / 100
        return tuple(c * k for c in rgb)

    def texts(self) -> dict[str, str]:
        out = {lb.button: _(lb.text) for lb in self.art.labels}
        out.update({b: assigned_text(a) for b, a in self.actions.items() if b in out})
        if self.blank in out:
            out[self.blank] = ""
        return out

    def states(self) -> dict[str, str]:
        out = {}
        for lb in self.art.labels:
            b = lb.button
            if self.actions.get(b) == "disabled":
                out[b] = "disabled"
            elif lb.button == "dpi" or (self.mode == "select" and b not in self.pickable):
                out[b] = "inaccessible" if self.mode == "select" else "default"
            if b == self.selected:
                out[b] = "selected"
            elif b == self.hover and out.get(b) != "inaccessible":
                out[b] = "hover"
        return out

    # ----------------------------------------------------------- geometry
    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        """As wide as the page allows, as tall as the canvas then needs (up to max_height)."""
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 320, self.natural_width, -1, -1
        cw, ch = self.art.canvas
        mx, my = C.DeviceArt.MARGIN
        width = for_size if for_size > 0 else self.natural_width
        height = min(self.max_height, round((width - mx) * ch / cw + my))
        return min(height, 220), height, -1, -1

    def _label_at(self, x: float, y: float) -> C.ButtonLabel | None:
        return self.art.label_at(x, y, self.get_width(), self.get_height())

    # -------------------------------------------------------------- input
    def _hover_at(self, x: float, y: float) -> None:
        lb = self._label_at(x, y) if x >= 0 else None
        hover = lb.button if lb is not None and self.mode == "select" and lb.button in self.pickable else None
        self.set_cursor_from_name("pointer" if hover else None)
        if hover != self.hover:
            self.hover = hover
            self.queue_draw()

    def _click_at(self, x: float, y: float) -> None:
        if self.mode != "select":
            return
        lb = self._label_at(x, y)
        if lb is None:
            self.select(None)  # a click beside the boxes lets the button go, as on the keyboard
        elif lb.button in self.pickable:
            self.select(lb.button)

    def _tooltip(self, _w, x, y, _keyboard, tooltip) -> bool:
        lb = self._label_at(x, y)
        if lb is None:
            return False
        if lb.button == "dpi":
            text = _(DPI_TIP)
        else:
            text = self.names.get(lb.button, _(lb.text))
            if lb.button in self.actions:
                text += "\n→ " + assigned_text(self.actions[lb.button])
        tooltip.set_text(text)
        return True

    # ------------------------------------------------------------ drawing
    def do_snapshot(self, snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        cr = snapshot.append_cairo(Graphene.Rect().init(0, 0, width, height))
        style = Adw.StyleManager.get_default()
        accent = ACCENT
        if hasattr(style, "get_accent_color_rgba"):  # libadwaita 1.6+: the system's accent colour
            rgba: Gdk.RGBA = style.get_accent_color_rgba()
            accent = (rgba.red, rgba.green, rgba.blue)
        render(cr, self.art, width, height, led=self.led(), texts=self.texts(), states=self.states(),
               dark=style.get_dark(), accent=accent)
