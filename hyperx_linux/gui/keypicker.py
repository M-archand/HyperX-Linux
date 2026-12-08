"""NGENUITY's keycap picker: a search bar over categories (Alphanumeric, Special, Media Keys, Mouse
Buttons) that open and close under their header, each a grid of keycaps. A click on a keycap gives its
action (a keymap action value: "a", "media:mute", "mouse:back") to the on_pick listeners. The catalogue
is keymap.KEYCAP_GROUPS."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk, Gtk  # noqa: E402

from .. import keymap  # noqa: E402
from ..i18n import _  # noqa: E402

# the media keys NGENUITY draws as icons; the others show their name
MEDIA_ICONS = {
    "media:play-pause": "media-playback-start-symbolic",
    "media:previous": "media-skip-backward-symbolic",
    "media:next": "media-skip-forward-symbolic",
    "media:stop": "media-playback-stop-symbolic",
    "media:volume-up": "audio-volume-high-symbolic",
    "media:volume-down": "audio-volume-low-symbolic",
    "media:mute": "audio-volume-muted-symbolic",
}
GROUP_ICONS = {
    "alphanumeric": "input-keyboard-symbolic",
    "special": "input-keyboard-symbolic",
    "media": "input-keyboard-symbolic",
    "mouse": "input-mouse-symbolic",
}
OPEN, CLOSED = "pan-down-symbolic", "pan-end-symbolic"


def _has_icon(name: str) -> bool:
    display = Gdk.Display.get_default()
    return display is not None and Gtk.IconTheme.get_for_display(display).has_icon(name)


def keycap(face: str, tooltip: str, on_click: Callable[[], None], *, icon: str | None = None,
           wide: bool = False) -> Gtk.Button:
    """A keycap: its face as plain text (two-word faces wrap onto two lines), or an icon if the theme has
    it; the full name as the tooltip. wide: room for a word or two (macros, "Original function")."""
    b = Gtk.Button(css_classes=["hx-keycap"], halign=Gtk.Align.START, tooltip_text=tooltip)
    if icon is not None and _has_icon(icon):
        b.set_child(Gtk.Image(icon_name=icon, pixel_size=18))
    else:
        label = Gtk.Label(label=face, wrap=True, justify=Gtk.Justification.CENTER, css_classes=["hx-keycap-face"])
        if not wide:
            label.set_max_width_chars(6)
        b.set_child(label)
    if wide:
        b.set_size_request(104, 46)
    b.connect("clicked", lambda _b: on_click())
    return b


@dataclass
class Category:
    """One category of the picker: its header (with the chevron) over the keycaps it reveals."""
    box: Gtk.Box
    header: Gtk.Button
    chevron: Gtk.Image
    revealer: Gtk.Revealer
    flow: Gtk.FlowBox
    values: tuple[str, ...]


class KeyPicker(Gtk.Box):
    """The search bar and the categories, all closed at first. Typing opens the categories with a match
    and shows only the matching keycaps (by face, full name or id); clearing the search brings back the
    categories that were open before."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.on_pick: list[Callable[[str], None]] = []
        self.caps: dict[str, Gtk.Button] = {}
        self.groups: dict[str, Category] = {}
        self._cells: dict[str, Gtk.Widget] = {}  # action -> its FlowBoxChild
        self._hay: dict[str, str] = {}  # action -> what a search looks in, lower case
        self._saved: dict[str, bool] | None = None  # the categories open before the search
        self.search = Gtk.SearchEntry(placeholder_text=_("Search keys or buttons"), hexpand=False,
                                      width_request=260, halign=Gtk.Align.START)
        self.search.connect("search-changed", lambda e: self.filter(e.get_text()))
        self.append(self.search)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for gid, title, values in keymap.KEYCAP_GROUPS:
            body.append(self._category(gid, title, values))
        self.empty = Gtk.Label(label=_("No keys match"), css_classes=["hx-dim"], visible=False)
        body.append(self.empty)
        self.append(Gtk.ScrolledWindow(child=body, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))

    def _category(self, gid: str, title: str, values: tuple[str, ...]) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Gtk.Button(css_classes=["flat", "hx-category"])
        inner = Gtk.Box(spacing=8)
        inner.append(Gtk.Image(icon_name=GROUP_ICONS[gid], pixel_size=16))
        inner.append(Gtk.Label(label=_(title), xalign=0, hexpand=True))
        chevron = Gtk.Image(icon_name=CLOSED)
        inner.append(chevron)
        header.set_child(inner)
        header.connect("clicked", lambda _b: self.set_expanded(gid, not self.expanded(gid)))
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=8, row_spacing=8,
                           min_children_per_line=6, max_children_per_line=40, homogeneous=False,
                           valign=Gtk.Align.START, margin_top=6, margin_bottom=6, margin_start=6,
                           margin_end=6)  # GTK 4.6 needs the minimum
        for v in values:
            face, name = keymap.keycap_face(v), keymap.keycap_name(v)
            cap = keycap(_(face), _(name), lambda v=v: self._pick(v), icon=MEDIA_ICONS.get(v))
            flow.append(cap)
            self.caps[v] = cap
            self._cells[v] = cap.get_parent()
            self._hay[v] = " ".join([_(face), face, _(name), name, v]).lower()
        revealer = Gtk.Revealer(reveal_child=False, transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                child=flow)
        box.append(header)
        box.append(revealer)
        self.groups[gid] = Category(box, header, chevron, revealer, flow, values)
        return box

    # ------------------------------------------------------------ state
    def expanded(self, gid: str) -> bool:
        return self.groups[gid].revealer.get_reveal_child()

    def set_expanded(self, gid: str, on: bool) -> None:
        g = self.groups[gid]
        g.revealer.set_reveal_child(on)
        g.chevron.set_from_icon_name(OPEN if on else CLOSED)

    def filter(self, text: str) -> None:
        """Show the keycaps whose face, full name or id holds `text`, in their categories, opened; ""
        shows everything again, with the categories open as they were before the search."""
        q = text.strip().lower()
        if q and self._saved is None:
            self._saved = {gid: self.expanded(gid) for gid in self.groups}
        found = False
        for gid, g in self.groups.items():
            hits = 0
            for v in g.values:
                match = not q or q in self._hay[v]
                self._cells[v].set_visible(match)
                hits += match
            if q:
                g.box.set_visible(hits > 0)
                if hits:
                    self.set_expanded(gid, True)
                    found = True
            else:
                g.box.set_visible(True)
        if not q and self._saved is not None:
            for gid, on in self._saved.items():
                self.set_expanded(gid, on)
            self._saved = None
        self.empty.set_visible(bool(q) and not found)

    def visible_keys(self, gid: str) -> list[str]:
        """The actions whose keycaps show in a category; [] when the category is hidden."""
        g = self.groups[gid]
        if not g.box.get_visible():
            return []
        return [v for v in g.values if self._cells[v].get_visible()]

    def set_current(self, action: str | None) -> None:
        """Mark the keycap of what the selected button does now; None: no keycap marked."""
        for v, cap in self.caps.items():
            (cap.add_css_class if v == action else cap.remove_css_class)("hx-current")

    def _pick(self, action: str) -> None:
        for fn in self.on_pick:
            fn(action)
