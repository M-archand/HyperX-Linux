"""What depends on the installed libraries: PyGObject's cairo support, GTK features newer than the
oldest supported release, and the dialogs.

Oldest supported: GTK 4.14 + libadwaita 1.5 + PyGObject 3.48 (Ubuntu 24.04 / Pop!_OS 24.04, Alpine
3.20; Python 3.12 rules out anything older). Older systems use the Flatpak. Widgets up to that
release are used directly; only newer ones need a gtk() check.
"""
from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402


def _cairo_ok() -> bool:
    """PyGObject can hand cairo contexts to Python (python3-gi-cairo on Debian/Ubuntu); without it,
    every cairo draw function raises "Couldn't find foreign struct converter for 'cairo.Context'"."""
    try:
        gi.require_foreign("cairo")
        return True
    except ImportError:
        return False


CAIRO = _cairo_ok()
GTK = (Gtk.get_major_version(), Gtk.get_minor_version())


def gtk(minor: int) -> bool:
    return GTK >= (4, minor)


def property_row(title: str, subtitle: str = "") -> Adw.ActionRow:
    row = Adw.ActionRow(title=title, subtitle=subtitle, subtitle_selectable=True)
    row.add_css_class("property")
    return row


def present_about(parent: Gtk.Window | None, name: str, icon: str, version: str, website: str,
                  comments: str) -> None:
    Adw.AboutDialog(application_name=name, application_icon=icon, version=version, website=website,
                    license_type=Gtk.License.GPL_3_0, comments=comments).present(parent)


def present_preferences(parent: Gtk.Window | None, page: Adw.PreferencesPage) -> None:
    dialog = Adw.PreferencesDialog()
    dialog.add(page)
    dialog.present(parent)


def confirm(parent: Gtk.Widget, heading: str, body: str, accept: str, cancel: str,
            on_accept: Callable[[], None]) -> None:
    """Ask before something destructive; on_accept runs only on the destructive button."""
    d = Adw.AlertDialog(heading=heading, body=body)
    d.add_response("cancel", cancel)
    d.add_response("accept", accept)
    d.set_response_appearance("accept", Adw.ResponseAppearance.DESTRUCTIVE)
    d.connect("response", lambda _d, r: r == "accept" and on_accept())
    d.present(parent.get_root() if parent is not None else None)
