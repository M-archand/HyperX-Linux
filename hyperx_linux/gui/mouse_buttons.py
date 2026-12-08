"""NGENUITY's Buttons tab for a mouse with a labelled picture (MousePreview): the button is picked on the
picture, where its box is drawn empty until something is chosen for it. Below, an Assignments column
(Keys / Buttons, Macro, Other, and Reset) and, beside it, what the chosen category offers: the keycap
picker (search and Alphanumeric, Special, Media and Mouse categories), the macros, or the other actions
(original function, disabled, the device's own actions, run a command).

Picking a button sends nothing; choosing an action sends the button map with only that button changed.
The picture and the panel show the new action once the value comes back from the device's session.
Devices without a picture (headsets) keep widgets.button_map, a row per button."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from .. import controls as C  # noqa: E402
from ..i18n import _  # noqa: E402
from . import keypicker, mouse  # noqa: E402

CATEGORIES = (("keys", "Keys / Buttons", "input-keyboard-symbolic"),
              ("macro", "Macro", "media-record-symbolic"),
              ("other", "Other", "view-more-symbolic"))
RUN = "run:"


def _flow(**kw) -> Gtk.FlowBox:
    return Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=8, row_spacing=8,
                       valign=Gtk.Align.START, **kw)


def _scrolled(child: Gtk.Widget) -> Gtk.ScrolledWindow:
    return Gtk.ScrolledWindow(child=child, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)


def _mark(caps: dict[str, Gtk.Button], value: str | None) -> None:
    for v, cap in caps.items():
        (cap.add_css_class if v == value else cap.remove_css_class)("hx-current")


class ButtonsPanel(Gtk.Box):
    """The Buttons tab of a mouse page. ctrls: the Buttons group's controls (the ButtonMap, the optional
    MacroList, and the rest, such as "Last button pressed", shown on the Other page)."""

    def __init__(self, ctx, ctrls: list[C.Control], preview: mouse.MousePreview):
        super().__init__(spacing=8)
        from .page import rows_list, section  # here: page imports this module
        self.ctx = ctx
        self.preview = preview
        self.bmap: C.ButtonMap = next(c for c in ctrls if isinstance(c, C.ButtonMap))
        macros = next((c for c in ctrls if isinstance(c, C.MacroList)), None)
        rest = [c for c in ctrls if c is not self.bmap and c is not macros]
        self.current: dict[str, str] = {}
        self.names = {b: _(label) for b, label in self.bmap.buttons}
        self.selected: str | None = None
        self.macro_caps: dict[str, Gtk.Button] = {}

        # left: the categories, and giving the button its original function back
        self.categories = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, css_classes=["hx-tree"])
        for cid, label, icon in CATEGORIES:
            r = Gtk.ListBoxRow()
            b = Gtk.Box(spacing=8)
            b.append(Gtk.Image(icon_name=icon, pixel_size=16))
            b.append(Gtk.Label(label=_(label), xalign=0))
            r.set_child(b)
            r.cid = cid
            self.categories.append(r)
        self.reset = Gtk.Button(css_classes=["hx-secondary"], valign=Gtk.Align.END, vexpand=True,
                                tooltip_text=_("Give the button its original function back"))
        inner = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        inner.append(Gtk.Image(icon_name="edit-undo-symbolic"))
        inner.append(Gtk.Label(label=_("Reset")))
        self.reset.set_child(inner)
        self.reset.connect("clicked", lambda _b: self.assign("default"))
        left = section(_("Assignments"), self.categories, self.reset, scroll=False)
        left.set_hexpand(False)
        left.set_size_request(200, -1)

        # right: the selected button, what it does now, and the choices of the category
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.title = Gtk.Label(xalign=0, css_classes=["hx-section-title"])
        self.now = Gtk.Label(xalign=0, css_classes=["hx-dim", "caption"])
        header.append(self.title)
        header.append(self.now)
        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)

        self.picker = keypicker.KeyPicker()
        self.picker.on_pick.append(self.assign)
        self.pages.add_named(self.picker, "keys")

        macro_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.macro_flow = _flow(max_children_per_line=12)
        macro_page.append(self.macro_flow)
        self.macro_empty = Gtk.Label(label=_("No macros yet: make one below"), xalign=0, css_classes=["hx-dim"])
        macro_page.append(self.macro_empty)
        self.macros_row = None
        if macros is not None:
            self.macros_row = ctx.build(macros)
            self.macros_row.on_change.append(self.set_macros)
            macro_page.append(rows_list([self.macros_row]))
        self.pages.add_named(_scrolled(macro_page), "macro")

        other_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.other_flow = _flow(max_children_per_line=12)
        self.other_caps: dict[str, Gtk.Button] = {}
        others = [("default", "Original function"), ("disabled", "Disabled"), *self.bmap.device_actions]
        for v, label in others:
            text = _(label)
            cap = keypicker.keycap(text, text, lambda v=v: self.assign(v), wide=True)
            self.other_flow.append(cap)
            self.other_caps[v] = cap
        other_page.append(self.other_flow)
        self.run_row = Adw.ActionRow(title=_("Run a command…"))
        self.command = Gtk.Entry(placeholder_text="playerctl next", hexpand=True, valign=Gtk.Align.CENTER)
        self.save = Gtk.Button(label=_("Save"), valign=Gtk.Align.CENTER, css_classes=["suggested-action"])
        self.save.connect("clicked", lambda _b: self._run())
        self.command.connect("activate", lambda _e: self._run())
        self.run_row.add_suffix(self.command)
        self.run_row.add_suffix(self.save)
        other_page.append(rows_list([self.run_row]))
        if rest:
            other_page.append(rows_list([ctx.build(c) for c in rest]))
        self.pages.add_named(_scrolled(other_page), "other")

        right = section("", header, self.pages, scroll=False)
        self.categories.connect("row-selected",
                                lambda _lb, r: r is not None and self.pages.set_visible_child_name(r.cid))
        self.categories.select_row(self.categories.get_row_at_index(0))
        if not ctx.can_write(self.bmap):
            tip = _("Not confirmed on this model yet: enable experimental drivers in Preferences to use it")
            left.set_tooltip_text(tip)
            right.set_tooltip_text(tip)
        self.append(left)
        self.append(right)

        preview.on_select.append(self.set_button)
        ctx.register(self.bmap.id, self.update)
        self.set_macros([])
        self.set_button(None)

    # ------------------------------------------------------------ state
    def set_button(self, button: str | None) -> None:
        """The button picked on the picture; None: no button picked."""
        self.selected = button if button in self.names else None
        action = self.current.get(self.selected, "") if self.selected else ""
        self.command.set_text(action[len(RUN):] if action.startswith(RUN) else "")
        self._refresh()
        self._gate()

    def update(self, v) -> None:
        """The ButtonMap's value."""
        self.current = dict(v or {})
        self._refresh()

    def set_macros(self, names: list[str]) -> None:
        while (child := self.macro_flow.get_first_child()) is not None:
            self.macro_flow.remove(child)
        self.macro_caps = {}
        for n in names:
            cap = keypicker.keycap(n, _("Macro: {}").format(n), lambda n=n: self.assign(f"macro:{n}"), wide=True)
            self.macro_flow.append(cap)
            self.macro_caps[n] = cap
        self.macro_empty.set_visible(not names)
        self._refresh()

    def show_page(self, cid: str) -> None:
        """Open a category of the Assignments column: "keys", "macro" or "other"."""
        row = self.categories.get_first_child()
        while row is not None:
            if getattr(row, "cid", None) == cid:
                self.categories.select_row(row)
                return
            row = row.get_next_sibling()

    def _refresh(self) -> None:
        sel = self.selected
        if sel is None:
            self.title.set_label(_("Click a button on the mouse to change it"))
            self.now.set_label("")
            self.picker.set_current(None)
            _mark(self.macro_caps, None)
            _mark(self.other_caps, None)
            return
        action = self.current.get(sel)
        self.title.set_label(self.names[sel])
        self.now.set_label(_("Now: {}").format(mouse.assigned_text(action) if action is not None
                                               else _("Original function")))
        self.picker.set_current(action)
        _mark(self.macro_caps, action[len("macro:"):] if action and action.startswith("macro:") else None)
        _mark(self.other_caps, action if action is not None else "default")

    def _gate(self) -> None:
        """The choices only work with a button picked (and a map that can be written)."""
        on = self.selected is not None and self.ctx.can_write(self.bmap)
        for w in (self.picker, self.macro_flow, self.other_flow, self.run_row, self.reset):
            w.set_sensitive(on)

    # ----------------------------------------------------------- actions
    def assign(self, action: str) -> None:
        """Give the selected button `action` ("default": its original function). The button stays
        selected; its box shows the action once the value comes back."""
        sel = self.selected
        if sel is None or not self.ctx.can_write(self.bmap):
            return
        new = {k: v for k, v in self.current.items() if k != sel}
        if action != "default":
            new[sel] = action
        self.ctx.set(self.bmap.id, new, False)
        self.preview.fill()

    def _run(self) -> None:
        text = self.command.get_text().strip()
        if text:
            self.assign(RUN + text)
