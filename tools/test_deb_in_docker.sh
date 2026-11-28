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
# desktop-file-utils is not a dependency of the package - it is a dependency of this
# test. Without it the `desktop-file-validate` line below prints "command not found" and
# the `|| true` swallows it, so both .desktop files go unchecked on the target.
apt-get install -y -qq --no-install-recommends file desktop-file-utils >/dev/null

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
# The .paths manifest was written from the staging tree at build time; dpkg -L is what
# this machine ended up with. Comparing them catches a file that was staged, listed, and
# then landed somewhere else - which no amount of reading the archive would show.
dpkg -L fancy-pants | sort > /tmp/owned
sort /pkg/fancy-pants_*.paths > /tmp/want
missing=0
while read -r f; do
    grep -qxF "$f" /tmp/owned || { echo "dpkg does not own $f"; missing=1; }
done < /tmp/want
test "$missing" = 0
# and nothing extra: every regular file the package owns is one we meant to install.
# (dpkg -L also lists directories it created, so those are filtered out.)
dpkg -L fancy-pants | while read -r f; do test -f "$f" && echo "$f"; done | sort > /tmp/files
test ! -s "$(comm -13 /tmp/want /tmp/files | tee /tmp/extra)" || {
    echo "the package owns files nobody staged:"; cat /tmp/extra; exit 1; }
wc -l < /tmp/want | xargs echo "installed files:"

# A few paths by hand, so the manifest cannot quietly become the only opinion.
grep -qxF /usr/bin/fancy-pants /tmp/owned
grep -qxF /usr/share/applications/fancy-pants.desktop /tmp/owned
grep -qxF /etc/xdg/autostart/fancy-pants.desktop /tmp/owned
grep -qxF /usr/share/icons/hicolor/48x48/apps/fancy-pants.png /tmp/owned
grep -qxF /usr/lib/python3/dist-packages/fancypants/diagnose.py /tmp/owned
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
desktop-file-validate /usr/share/applications/fancy-pants.desktop \
    || { echo "the menu entry does not validate on a real install"; exit 1; }
desktop-file-validate /etc/xdg/autostart/fancy-pants.desktop \
    || { echo "the autostart entry does not validate on a real install"; exit 1; }
echo "both .desktop files validate"
grep -E '^(Exec|StartupWMClass)=' /usr/share/applications/fancy-pants.desktop
grep -E '^Exec=' /etc/xdg/autostart/fancy-pants.desktop

echo "== the CLI runs headless, which is how a user diagnoses a broken session =="
fancy-pants status | head -5 || true
fancy-pants monitors --json | python3 -c "import json,sys; json.load(sys.stdin)" || true
# The per-press drag tracer moved out of tools/ into the package for exactly this user:
# someone who installed a .deb has no checkout to go find a script in.
fancy-pants --help | tr ',' '\n' | grep -qE '^[[:space:]]*diagnose-drag$'
fancy-pants diagnose-drag --help | grep -q -- '--seconds'

echo "== removing the package keeps user config and leaves no dangling files =="
mkdir -p /root/.config/fancy-pants && echo '{}' > /root/.config/fancy-pants/config.json
apt-get remove -y -qq fancy-pants
test ! -e /usr/bin/fancy-pants
test ! -e /etc/xdg/autostart/fancy-pants.desktop
test "$(ls /usr/share/icons/hicolor/*/apps/fancy-pants.png 2>/dev/null | wc -l)" = 0
test -f /root/.config/fancy-pants/config.json && echo "user config survived removal (intended)"

echo
echo "SMOKE TEST PASSED"
