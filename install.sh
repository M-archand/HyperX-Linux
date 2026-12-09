#!/bin/sh
# Install HyperX Linux for the current user, dependencies included. POSIX sh (bash, dash, BusyBox).
#
#   From a clone:     ./install.sh [options]
#   Without cloning:  curl -fsSL https://raw.githubusercontent.com/M-archand/HyperX-Linux/main/install.sh | sh
#                     (options go after "sh -s --", e.g. "| sh -s -- --no-autostart")
#
#   --no-autostart   don't start in the tray at login
#   --no-deps        don't install Python, PyGObject, GTK 4 and libadwaita with the package manager
#   --rules-only     only install the udev rules (e.g. for the Flatpak)
#   --uninstall      remove everything this script installed
#
# Root is needed for the packages and the udev rules: sudo, doas or run0, whichever exists.
# Everything runs from main() at the end, so a piped script is read completely before it starts.
set -eu

REPO="https://github.com/M-archand/HyperX-Linux"
TARBALL="${HYPERX_LINUX_TARBALL:-$REPO/archive/refs/heads/main.tar.gz}"
APP_ID="io.github.m_archand.HyperXLinux"
LEGACY_APP_ID="io.github.gabrielroncari.HyperXLinux"   # the original project's (hyperx_linux.LEGACY_APP_IDS)
BIN="$HOME/.local/bin/hyperx-linux"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DOWNLOADED="$DATA/hyperx-linux/app"
APPS="$DATA/applications"
ICON="$DATA/icons/hicolor/scalable/apps/$APP_ID.svg"
AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
RULE=/etc/udev/rules.d/70-hyperx-linux.rules   # udev.RULES_PATH; also needed by --uninstall, before any download
ME=$(id -un)
SRC=$(cd "$(dirname "$0")" && pwd)

say() { printf '%s\n' "$*"; }

as_root() {
    if [ "$(id -u)" = 0 ]; then "$@"
    elif command -v sudo >/dev/null 2>&1; then sudo "$@"
    elif command -v doas >/dev/null 2>&1; then doas "$@"
    elif command -v run0 >/dev/null 2>&1; then run0 "$@"
    else say "Need root for: $*  (install sudo or doas, or run this as root)"; return 1
    fi
}

# Use the clone this script lives in; when piped from curl there is none, so download the latest
# version and hand over to the install.sh inside it, which always matches the code it installs
fetch_source() {
    [ -f "$SRC/hyperx_linux/__init__.py" ] && return 0
    say "Downloading HyperX Linux…"
    tmp=$(mktemp -d)
    if command -v curl >/dev/null 2>&1; then curl -fsSL "$TARBALL" -o "$tmp/src.tar.gz"
    elif command -v wget >/dev/null 2>&1; then wget -qO "$tmp/src.tar.gz" "$TARBALL"
    else say "curl or wget is needed to download HyperX Linux."; exit 1
    fi
    tar -xzo -f "$tmp/src.tar.gz" -C "$tmp"   # -o: files belong to whoever installs
    for dir in "$tmp"/*/; do   # old BusyBox also extracts GitHub's pax_global_header as a file
        [ -f "${dir}hyperx_linux/__init__.py" ] && break
    done
    [ -f "${dir}hyperx_linux/__init__.py" ] || { say "The download doesn't contain HyperX Linux: $TARBALL"; exit 1; }
    rm -rf "$DOWNLOADED"
    mkdir -p "$(dirname "$DOWNLOADED")"
    mv "${dir%/}" "$DOWNLOADED"
    rm -rf "$tmp"
    exec sh "$DOWNLOADED/install.sh" "$@"
}

python_ok() { python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; }
# a real import: the typelibs GTK depends on (cairo, Pango…) may be missing even when Gtk's is there,
# and so may PyGObject's cairo support (python3-gi-cairo), which the drawings need
gui_ok() {
    python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); from gi.repository import Gtk, Adw; gi.require_foreign("cairo")' \
        >/dev/null 2>&1
}

# Package-manager command for Python 3, PyGObject, pycairo, GTK 4 and libadwaita (empty: not automated)
deps_cmd() {
    if command -v apt-get >/dev/null 2>&1; then
        echo "apt-get install -y python3 python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1"
    elif command -v dnf >/dev/null 2>&1; then
        # gobject-introspection has cairo's typelib, which minimal installs lack
        echo "dnf install -y python3 python3-gobject python3-cairo gobject-introspection gtk4 libadwaita"
    elif command -v zypper >/dev/null 2>&1; then
        # openSUSE names Python modules after the interpreter: python313-gobject…
        v=$(python3 -c 'import sys; print("%d%d" % sys.version_info[:2])' 2>/dev/null || echo 3)
        echo "zypper --non-interactive install python3 python$v-gobject python$v-gobject-cairo typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1"
    elif command -v pacman >/dev/null 2>&1; then
        echo "pacman -S --needed --noconfirm python python-gobject python-cairo gtk4 libadwaita"
    elif command -v xbps-install >/dev/null 2>&1; then
        echo "xbps-install -Sy python3 python3-gobject python3-cairo gtk4 libadwaita"
    elif command -v apk >/dev/null 2>&1; then
        echo "apk add python3 py3-gobject3 py3-cairo gtk4.0 libadwaita"
    elif command -v eopkg >/dev/null 2>&1; then
        echo "eopkg install -y python3 python-gobject python-cairo libgtk-4 libadwaita"
    fi
}

deps_hint() {
    cmd=$(deps_cmd)
    if [ -n "$cmd" ]; then say "  sudo $cmd"
    elif command -v emerge >/dev/null 2>&1; then say "  emerge dev-python/pygobject dev-python/pycairo gui-libs/gtk gui-libs/libadwaita"
    elif [ -e /etc/NIXOS ]; then say "  add python3Packages.pygobject3, gtk4 and libadwaita to your configuration"
    else say "  install PyGObject (python3-gi), pycairo, GTK 4 and libadwaita from your distribution"
    fi
}

# shellcheck disable=SC2086  # $cmd is a list of words on purpose
install_deps() {
    if python_ok && gui_ok; then return 0; fi
    cmd=$(deps_cmd)
    if [ -z "$cmd" ]; then
        say "Install these with your package manager, then run this again:"; deps_hint; return 0
    fi
    say "Installing dependencies: $cmd"
    if as_root $cmd </dev/null; then return 0; fi
    case "$cmd" in   # a fresh system may not have downloaded the package lists yet
        apt-get*) if as_root apt-get update </dev/null && as_root $cmd </dev/null; then return 0; fi ;;
    esac
    say "Couldn't install the dependencies: see the package manager's errors above."
}

# The code being installed decides, as the app does for its "Update permissions" button: uaccess or a
# group, the rules for this system and the root script that installs them (hyperx_linux/udev.py)
hx() { PYTHONPATH="$SRC" python3 -m hyperx_linux "$@"; }

in_group() { id -nG "$ME" | tr ' ' '\n' | grep -qx "$1"; }

install_rules() {
    if [ -e /etc/NIXOS ]; then
        say "NixOS: /etc is generated, so add the rules to configuration.nix and rebuild:"
        say "  services.udev.extraRules = builtins.readFile $SRC/udev/70-hyperx-linux.rules;"
        return 0
    fi
    if ! command -v udevadm >/dev/null 2>&1; then
        say "No udev found (mdev or none): give your user access to the HyperX /dev/hidraw* nodes manually,"
        say "or run hyperx-linux as root. See the README."
        return 0
    fi
    group=$(hx udev-group)
    rules=$(hx udev-rules ${group:+--group "$group"})
    if [ -n "$group" ]; then say "No systemd-logind: access goes through the \"$group\" group."; fi
    if [ "$(cat "$RULE" 2>/dev/null)" = "$rules" ] && { [ -z "$group" ] || in_group "$group"; }; then
        return 0
    fi
    joining=
    if [ -n "$group" ] && ! in_group "$group"; then joining=1; fi
    say "Installing udev rules…"
    printf '%s\n' "$rules" | as_root sh -c "$(hx udev-root-script)" sh "$ME"
    if [ -n "$joining" ]; then say "Added $ME to \"$group\": log out and back in for it to take effect."; fi
}

desktop_entry() {
    sed -e "s|@BIN@|$BIN|" -e "s|@ARGS@|$1|" -e "s|@ICON@|$APP_ID|" -e 's| $||' "$SRC/data/hyperx-linux.desktop.in"
}

# The original project installed the same launcher and settings, under its own app ID: its menu entry,
# autostart entry and icon would start a second app that fights this one for the devices.
remove_legacy() {
    legacy="$APPS/$LEGACY_APP_ID.desktop $AUTOSTART/$LEGACY_APP_ID.desktop"
    legacy="$legacy $DATA/icons/hicolor/scalable/apps/$LEGACY_APP_ID.svg"
    found=
    for f in $legacy; do
        if [ -e "$f" ]; then rm -f "$f"; found=1; fi
    done
    if [ -n "$found" ]; then say "Removed the original HyperX Linux's menu entry, icon and autostart ($LEGACY_APP_ID)."; fi
    if command -v flatpak >/dev/null 2>&1 && flatpak info "$LEGACY_APP_ID" >/dev/null 2>&1; then
        say "The original HyperX Linux Flatpak is still installed: remove it with 'flatpak uninstall $LEGACY_APP_ID'."
    fi
}

uninstall() {
    rm -f "$BIN" "$APPS/$APP_ID.desktop" "$AUTOSTART/$APP_ID.desktop" "$ICON"
    remove_legacy
    rm -rf "$DOWNLOADED"
    rmdir "$DATA/hyperx-linux" 2>/dev/null || true
    if [ -e "$RULE" ]; then
        say "Removing udev rules…"
        if as_root rm -f "$RULE"; then as_root udevadm control --reload-rules || true
        else say "Couldn't remove $RULE: delete it as root."; fi
    fi
    say "Uninstalled. Settings are kept in ~/.config/hyperx-linux."
}

main() {
    want_autostart=1 want_deps=1 rules_only=
    for arg in "$@"; do
        case "$arg" in
            --no-autostart) want_autostart= ;;
            --no-deps) want_deps= ;;
            --rules-only) rules_only=1 ;;
            --uninstall) uninstall; return 0 ;;
            *) say "usage: install.sh [--no-autostart] [--no-deps] [--rules-only] [--uninstall]" >&2; exit 2 ;;
        esac
    done

    fetch_source "$@"
    if [ -n "$want_deps" ] && [ -z "$rules_only" ]; then install_deps; fi
    if ! python_ok; then
        if command -v python3 >/dev/null 2>&1; then
            say "Python 3.12 or newer is required, found $(python3 -V 2>&1) (or use the Flatpak, see the README)."
        else
            say "Python 3 is not installed (or use the Flatpak, see the README)."
        fi
        exit 1
    fi
    if [ -n "$rules_only" ]; then install_rules; return 0; fi
    if ! gui_ok; then
        say "Note: GTK 4 / libadwaita for Python not found, so only the command line will work. To get the window:"
        deps_hint
        say "Distributions without GTK 4 (Debian 11, Ubuntu 20.04…) can use the Flatpak instead (see the README)."
    fi

    install_rules
    remove_legacy

    mkdir -p "$(dirname "$BIN")" "$APPS" "$(dirname "$ICON")"
    cat > "$BIN" <<EOF
#!/bin/sh
PYTHONPATH="$SRC\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m hyperx_linux "\$@"
EOF
    chmod +x "$BIN"
    cp "$SRC/data/icons/$APP_ID.svg" "$ICON"
    desktop_entry "" > "$APPS/$APP_ID.desktop"
    # written by the app's code, as its preference does; "default" keeps a choice made in the app
    if [ -n "$want_autostart" ]; then hx autostart default; else hx autostart off; fi
    if command -v update-desktop-database >/dev/null 2>&1; then update-desktop-database "$APPS" 2>/dev/null || true; fi

    say "Done. Open \"HyperX Linux\" from the app menu, or run 'hyperx-linux' (window) or 'hyperx-linux status' (terminal)."
    case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) say "Add ~/.local/bin to your PATH to use the command." ;; esac
}

main "$@"
