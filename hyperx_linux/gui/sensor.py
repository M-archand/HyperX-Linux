"""NGENUITY's Sensor page: five DPI stage cards, the DPI of the selected stage (box, slider, colour), and
the sensor's other settings beside them. Used when the driver has a DpiStages control.

Two "current" stages, as in NGENUITY: the *active* one is the stage the mouse uses (the radio dot; the
mouse's DPI button moves it too), the *selected* one is the stage the DPI row edits (the card with the
accent border). Selecting sends nothing; every other change sends the whole table, and the driver writes
only what changed. The stage rules live in hyperx_linux/dpi.py.
"""
from __future__ import annotations

import itertools
from contextlib import contextmanager

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from .. import controls as C  # noqa: E402
from .. import dpi  # noqa: E402
from ..i18n import _  # noqa: E402
from . import theme  # noqa: E402
from .keyboard import SwatchPicker  # noqa: E402
from .widgets import DEBOUNCE_MS  # noqa: E402

REPLACED = ("dpi", "dpi_stage")  # the stage cards and the slider do what these rows did
PAGE = (Gtk.ScrollType.PAGE_BACKWARD, Gtk.ScrollType.PAGE_FORWARD, Gtk.ScrollType.PAGE_UP,
        Gtk.ScrollType.PAGE_DOWN, Gtk.ScrollType.PAGE_LEFT, Gtk.ScrollType.PAGE_RIGHT)
_ids = itertools.count()


def _hex(rgb) -> str:
    return "#%02x%02x%02x" % tuple(rgb)


def _rgb(hex_: str) -> tuple[int, int, int]:
    h = hex_.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


class StageCard(Gtk.Box):
    """One stage: radio dot (active), number, menu, and its DPI. Click: edit it; right-click: menu."""

    def __init__(self, panel: SensorPanel, index: int, group: Gtk.CheckButton | None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["hx-stage"], hexpand=True)
        self.index = index
        head = Gtk.Box(spacing=6)
        self.radio = Gtk.CheckButton(valign=Gtk.Align.CENTER, tooltip_text=_("Use this stage now"))
        if group is not None:
            self.radio.set_group(group)
        self.radio.connect("toggled", lambda b: b.get_active() and not panel.syncing and panel.make_active(index))
        head.append(self.radio)
        head.append(Gtk.Label(label=str(index + 1), xalign=0, hexpand=True, css_classes=["hx-stage-number"]))

        menu = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.toggle = Gtk.Button(css_classes=["flat"])
        self.reset = Gtk.Button(label=_("Reset to default"), css_classes=["flat"])
        for button, action in ((self.toggle, panel.toggle), (self.reset, panel.reset)):
            button.connect("clicked", lambda _b, a=action: (self.menu.popdown(), a(index)))
            menu.append(button)
        self.menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, tooltip_text=_("More"),
                                   css_classes=["flat", "hx-stage-menu"], popover=Gtk.Popover(child=menu))
        head.append(self.menu)
        self.append(head)
        self.append(Gtk.Separator())
        value = Gtk.Box(spacing=4)
        self.dpi = Gtk.Label(label="—", css_classes=["hx-stage-dpi"])
        value.append(self.dpi)
        value.append(Gtk.Label(label=_("DPI"), css_classes=["hx-dim"], valign=Gtk.Align.END, margin_bottom=2))
        self.append(value)

        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._pressed, panel)
        self.add_controller(click)

    def _pressed(self, gesture, _n, x, y, panel: SensorPanel) -> None:
        picked = self.pick(x, y, Gtk.PickFlags.DEFAULT)
        for own in (self.radio, self.menu):  # they handle their own clicks
            if picked is not None and (picked == own or picked.is_ancestor(own)):
                return
        if gesture.get_current_button() == Gdk.BUTTON_SECONDARY:
            self.menu.popup()
        else:
            panel.select(self.index)

    def show(self, stage: dict, active: bool, selected: bool, can_disable: bool) -> None:
        on = stage["enabled"]
        self.dpi.set_label(str(stage["dpi"]))
        if active:
            self.radio.set_active(True)
        self.radio.set_sensitive(on)
        (self.add_css_class if selected else self.remove_css_class)("hx-stage-selected")
        (self.remove_css_class if on else self.add_css_class)("hx-stage-off")
        self.toggle.set_label(_("Disable stage") if on else _("Enable stage"))
        self.toggle.set_sensitive(can_disable or not on)
        self.reset.set_sensitive(on)


class SensorPanel(Gtk.Box):
    """Sensitivity (stage cards + DPI row) on the left, the other sensor settings on the right."""

    def __init__(self, ctx, ctrls: list[C.Control]):
        super().__init__(spacing=8)
        from .page import rows_list, section  # here: page imports this module
        self.ctx = ctx
        self.c: C.DpiStages = next(c for c in ctrls if isinstance(c, C.DpiStages))
        self.table: dict | None = None
        self.selected = 0
        self._syncing = 0
        self._timer = 0  # a slider change waiting to be sent

        # the stage colour on the slider and the swatch, per panel (pages of two mice side by side)
        self._accent = f"hx-dpi-{next(_ids)}"
        self._css = Gtk.CssProvider()
        self.connect("realize", lambda _w: Gtk.StyleContext.add_provider_for_display(
            self.get_display(), self._css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1))
        self.connect("unrealize", lambda _w: Gtk.StyleContext.remove_provider_for_display(
            self.get_display(), self._css))

        cards = Gtk.Box(spacing=8, homogeneous=True)
        self.cards: list[StageCard] = []
        for i in range(len(self.c.defaults)):
            card = StageCard(self, i, self.cards[0].radio if self.cards else None)
            self.cards.append(card)
            cards.append(card)

        row = Gtk.Box(spacing=12)
        row.append(Gtk.Label(label=_("DPI"), css_classes=["hx-section-title"], valign=Gtk.Align.CENTER))
        self.entry = Gtk.Entry(width_chars=6, max_width_chars=6, xalign=0.5, valign=Gtk.Align.CENTER,
                               input_purpose=Gtk.InputPurpose.DIGITS)
        self.entry.connect("activate", lambda _e: self.commit_text())
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda _f: self.commit_text())
        self.entry.add_controller(focus)
        row.append(self.entry)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, dpi.TRACK, 0.1)
        self.scale.set_hexpand(True)
        self.scale.set_draw_value(False)
        self.scale.set_valign(Gtk.Align.END)
        for cls in ("hx-dpi-scale", self._accent):
            self.scale.add_css_class(cls)
        for stop in self.c.stops:
            self.scale.add_mark(dpi.position(self.c, stop), Gtk.PositionType.TOP, str(stop))
        self.scale.connect("change-value", self._on_change_value)
        ctx.sp.attach(self.scale)
        row.append(self.scale)
        names = {hx: name for name, hx in theme.SWATCHES}
        self.picker = SwatchPicker(tuple((names.get(hx, hx.upper()), hx) for hx in self.c.palette))
        self.picker.on_change.append(lambda hx: self.syncing or self.set_color(hx))
        dot = Gtk.Box(css_classes=["hx-dpi-dot", f"{self._accent}-dot"], halign=Gtk.Align.CENTER,
                      valign=Gtk.Align.CENTER)
        self.swatch = Gtk.MenuButton(child=dot,
                                     css_classes=["flat", "hx-round"], valign=Gtk.Align.CENTER,
                                     tooltip_text=_("Stage color"), popover=Gtk.Popover(child=self.picker))
        row.append(self.swatch)

        title = Gtk.Box(spacing=6)
        title.append(Gtk.Label(label=_("Sensitivity"), xalign=0, css_classes=["hx-section-title"]))
        title.append(Gtk.Label(label="?", css_classes=["hx-help"], valign=Gtk.Align.CENTER,
                               tooltip_text=_("The DPI button on the mouse cycles through the enabled stages. "
                                              "Click a stage to change its DPI and color, click its dot to "
                                              "switch to it now, right-click it to disable or reset it. "
                                              "Changes last until the mouse is turned off, unless you save "
                                              "them to the mouse.")))
        row.set_vexpand(True)  # the DPI row in the middle of the space under the cards
        row.set_valign(Gtk.Align.CENTER)
        self.left = section("", cards, Gtk.Separator(margin_top=6, margin_bottom=2), row, scroll=False)
        self.left.prepend(title)
        if not ctx.can_write(self.c):
            self.left.set_sensitive(False)
        self.append(self.left)

        # polling, lift-off, and angle snapping only where the driver has it
        others = [c for c in ctrls if c is not self.c and c.id not in REPLACED]
        if others:
            right = section("", rows_list([ctx.build(c) for c in others]))
            right.set_hexpand(False)
            right.set_size_request(260, -1)
            self.append(right)
        ctx.register(self.c.id, self.update)

    # ------------------------------------------------------------ state
    @property
    def syncing(self) -> bool:
        return self._syncing > 0

    @contextmanager
    def _sync(self):
        """Widgets set from the table: their handlers must not send anything."""
        self._syncing += 1
        try:
            yield
        finally:
            self._syncing -= 1

    def update(self, value) -> None:
        """A table read from the mouse. While a slider change waits to be sent, the panel keeps its own."""
        if not isinstance(value, dict) or self._timer:
            return
        before = self.table["active"] if self.table else None
        self.table = value
        if before is None or value["active"] != before:  # page opened, or the DPI button: edit that stage
            self.selected = value["active"]
        elif not value["stages"][self.selected]["enabled"]:
            self.selected = value["active"]
        self.render()

    def render(self) -> None:
        t = self.table
        if t is None:
            return
        stage = t["stages"][self.selected]
        with self._sync():
            for i, card in enumerate(self.cards):
                card.show(t["stages"][i], i == t["active"], i == self.selected, dpi.can_disable(t, i))
            self.entry.set_text(str(stage["dpi"]))
            self.scale.set_value(dpi.position(self.c, stage["dpi"]))
            self.picker.set_hex(_hex(stage["color"]))
        color = _hex(stage["color"])
        self._css.load_from_string(f"scale.{self._accent} trough highlight {{ background-color: {color}; }}\n"
                                   f".{self._accent}-dot {{ background-color: {color}; }}\n")

    # ---------------------------------------------------------- actions
    def _commit(self, new: dict) -> None:
        self.table = new
        self.render()
        self._send()

    def _send(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        self.ctx.set(self.c.id, self.table, False)

    def _later(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)

        def fire():
            self._timer = 0
            self._send()
            return False
        self._timer = GLib.timeout_add(DEBOUNCE_MS, fire)

    def select(self, i: int) -> None:
        """Edit stage i (sends nothing). A disabled stage can't be picked."""
        if self.table and self.table["stages"][i]["enabled"]:
            self.selected = i
            self.render()

    def make_active(self, i: int) -> None:
        if self.table is None:
            return
        new = dpi.set_active(self.table, i)
        if new is self.table:  # disabled: the dot goes back
            self.render()
            return
        self.selected = i
        self._commit(new)

    def toggle(self, i: int) -> None:
        if self.table is None:
            return
        new = dpi.toggle_enabled(self.table, i)
        if new is self.table:
            return
        if new["stages"][i]["enabled"]:
            self.selected = i
        elif self.selected == i:
            self.selected = dpi.first_enabled(new)
        self._commit(new)

    def reset(self, i: int) -> None:
        if self.table is not None:
            new = dpi.reset(self.c, self.table, i)
            if new != self.table:
                self._commit(new)

    def commit_text(self) -> None:
        """The DPI box: Enter or leaving it. Text that isn't a number puts the old value back."""
        if self.table is None:
            return
        old = self.table["stages"][self.selected]["dpi"]
        new = dpi.parse_text(self.c, self.entry.get_text(), old)
        if new == old:
            self.render()  # shows the value as the mouse has it
        else:
            self._commit(dpi.set_dpi(self.c, self.table, self.selected, new))

    def set_color(self, hex_: str) -> None:
        if self.table is not None and _rgb(hex_) != tuple(self.table["stages"][self.selected]["color"]):
            self._commit(dpi.set_color(self.table, self.selected, _rgb(hex_)))

    def _on_change_value(self, scale: Gtk.Scale, scroll: Gtk.ScrollType, value: float) -> bool:
        """Dragging maps the track to DPI piecewise-linearly; arrow keys move one step, Page keys one stop."""
        if self.table is None:
            return True
        c, cur = self.c, self.table["stages"][self.selected]["dpi"]
        if scroll == Gtk.ScrollType.JUMP:
            new = dpi.dpi_at(c, value)
        elif scroll == Gtk.ScrollType.START:
            new = c.min
        elif scroll == Gtk.ScrollType.END:
            new = c.max
        elif value == scale.get_value():
            return True  # at an end already
        else:
            up = value > scale.get_value()
            if scroll in PAGE:
                stops = c.stops or (c.min, c.max)
                new = (next((s for s in stops if s > cur), c.max) if up
                       else next((s for s in reversed(stops) if s < cur), c.min))
            else:
                new = dpi.normalize(c, cur + (c.step if up else -c.step))
        if new != cur:
            self.table = dpi.set_dpi(c, self.table, self.selected, new)
            self._later()
        self.render()
        return True
