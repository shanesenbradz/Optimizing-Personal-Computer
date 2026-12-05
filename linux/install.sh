#!/bin/sh
# OPC V7 for Linux installer
#
#   ./install.sh               install for you only (~/.local), no password needed
#   sudo ./install.sh --system install for every account (/opt/opc-v7), recommended
#   ./install.sh --uninstall   remove the per-user install (add sudo and --system for the other one)
#
# The system install is owned by root, so nobody can change the code that pkexec runs as root.
set -e
SRC=$(dirname "$(readlink -f "$0")")
MODE=user
[ "$1" = "--system" ] && MODE=system
[ "$2" = "--system" ] && MODE=system
ACTION=install
[ "$1" = "--uninstall" ] && ACTION=uninstall

if [ "$MODE" = system ]; then
    if [ "$(id -u)" != 0 ]; then echo "Run with sudo for a system install."; exit 1; fi
    APP=/opt/opc-v7
    BIN=/usr/local/bin
    DESK=/usr/share/applications
    ICONS=/usr/share/icons/hicolor/256x256/apps
else
    APP="$HOME/.local/share/opc-v7"
    BIN="$HOME/.local/bin"
    DESK="$HOME/.local/share/applications"
    ICONS="$HOME/.local/share/icons/hicolor/256x256/apps"
fi

if [ "$ACTION" = uninstall ]; then
    rm -rf "$APP" "$BIN/opc-v7" "$DESK/opc-v7.desktop" "$ICONS/opc-v7.png"
    echo "OPC V7 removed. Your settings and logs are in ~/.config/opcv7 and ~/.local/state/opcv7."
    exit 0
fi

mkdir -p "$APP" "$BIN" "$DESK" "$ICONS"
install -m 755 "$SRC/opc-v7-linux.py" "$APP/opc-v7-linux.py"
install -m 755 "$SRC/opc-v7" "$APP/opc-v7"
install -m 644 "$SRC/opc-v7.png" "$APP/opc-v7.png"
install -m 644 "$SRC/opc-v7.png" "$ICONS/opc-v7.png"
ln -sf "$APP/opc-v7" "$BIN/opc-v7"

cat > "$DESK/opc-v7.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=OPC V7
GenericName=System Cleaner
Comment=Clean, repair and tune Linux, and manage Remote Desktop
Exec=$APP/opc-v7
Icon=opc-v7
Terminal=false
Categories=System;Utility;Settings;
Keywords=clean;optimize;cache;tune;rdp;remote;xrdp;
StartupWMClass=opc-v7
EOF
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESK" >/dev/null 2>&1 || true

if ! /usr/bin/python3 -c "import gi; gi.require_version('Gtk', '3.0')" >/dev/null 2>&1; then
    echo "Note: GTK 3 for Python is missing. Install it first:"
    echo "  Ubuntu, Debian, Mint:  sudo apt install python3-gi gir1.2-gtk-3.0"
    echo "  Fedora:                sudo dnf install python3-gobject gtk3"
    echo "  Arch:                  sudo pacman -S python-gobject gtk3"
fi
echo "OPC V7 installed to $APP. Open it from your app menu or run: opc-v7"
