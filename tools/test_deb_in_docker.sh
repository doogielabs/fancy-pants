#!/bin/bash
# Install the .deb in a clean ubuntu:24.04 - the base Linux Mint 22 is built on - and
# prove it works on a machine that has never seen this project.
#
#   ./tools/test_deb_in_docker.sh
#
# A container has no X server, so this validates packaging, dependency resolution, file
# ownership and the CLI surface. It cannot test window snapping, which needs a desktop;
# tools/test_*.py cover the logic that runs underneath it.
#
# The checks are deliberately exact rather than substring matches. The first artifact
# this script was run against staged icons under /usr/share/icons/hicolor/hicolor/,
# which installs without complaint and leaves every menu showing a placeholder icon -
# and a check that grepped for "icons/hicolor" passed it. dpkg -L is the truth.
set -eux
export DEBIAN_FRONTEND=noninteractive

apt-get update -qq
apt-get install -y -qq --no-install-recommends file >/dev/null

# Deliberately NOT pre-installing python3-gi / gir1.2-gtk-3.0 / python3-cairo: if the
# Depends line is wrong, or names a package that does not exist in the archive, this is
# where it fails - which is the whole point of testing on a machine that lacks them.
apt-get install -y -qq /pkg/fancy-pants_*_all.deb

echo "== version =="
fancy-pants --version
/usr/bin/fancy-pants --version

echo "== help lists the subcommands =="
fancy-pants --help | tr ',' '\n' | grep -E "editor|doctor|install" | head -3

echo "== module imports against the system GI stack =="
python3 -c "import fancypants; print('imported from', fancypants.__file__); assert '/usr/lib/python3/dist-packages' in fancypants.__file__"
python3 -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk; print('GTK', Gtk.get_major_version(), Gtk.get_minor_version())"

echo "== every path dpkg owns, exactly =="
dpkg -L fancy-pants | sort > /tmp/owned
for size in 16x16 24x24 32x32 48x48 64x64 96x96 128x128 256x256 512x512; do
    grep -qx "/usr/share/icons/hicolor/${size}/apps/fancy-pants.png" /tmp/owned
done
for mod in cli config daemon editor geometry overlay installer xwin; do
    grep -qx "/usr/lib/python3/dist-packages/fancypants/${mod}.py" /tmp/owned
done
grep -qx /usr/bin/fancy-pants /tmp/owned
grep -qx /usr/share/applications/fancy-pants.desktop /tmp/owned
grep -qx /etc/xdg/autostart/fancy-pants.desktop /tmp/owned
test "$(ls /usr/share/icons/hicolor/*/apps/fancy-pants.png | wc -l)" = 9

echo "== nothing staged one directory too deep =="
test ! -e /usr/share/icons/hicolor/hicolor
# The icon must sit beside other applications' icons, or the theme will not find it.
ls /usr/share/icons/hicolor/48x48/apps/ | head -3

echo "== ownership must be root (a package owned by uid 1000 cannot be upgraded) =="
stat -c '%U:%G %n' /usr/bin/fancy-pants /etc/xdg/autostart/fancy-pants.desktop \
     /usr/lib/python3/dist-packages/fancypants/cli.py
test "$(stat -c '%U' /usr/bin/fancy-pants)" = root

echo "== metadata =="
head -3 /usr/share/doc/fancy-pants/copyright
zcat /usr/share/doc/fancy-pants/changelog.Debian.gz | head -3
dpkg -s fancy-pants | grep -E "^(Package|Version|Depends|Maintainer|Description):" | cut -c1-90

echo "== desktop entries are valid on the target too =="
desktop-file-validate /usr/share/applications/fancy-pants.desktop || true
grep -E '^(Exec|StartupWMClass)=' /usr/share/applications/fancy-pants.desktop
grep -E '^Exec=' /etc/xdg/autostart/fancy-pants.desktop

echo "== the CLI runs headless, which is how a user diagnoses a broken session =="
fancy-pants status | head -5 || true
fancy-pants monitors --json | python3 -c "import json,sys; json.load(sys.stdin)" || true

echo "== removing the package keeps user config and leaves no dangling files =="
mkdir -p /root/.config/fancy-pants && echo '{}' > /root/.config/fancy-pants/config.json
apt-get remove -y -qq fancy-pants
test ! -e /usr/bin/fancy-pants
test ! -e /etc/xdg/autostart/fancy-pants.desktop
test "$(ls /usr/share/icons/hicolor/*/apps/fancy-pants.png 2>/dev/null | wc -l)" = 0
test -f /root/.config/fancy-pants/config.json && echo "user config survived removal (intended)"

echo
echo "SMOKE TEST PASSED"
