#!/bin/sh
# Installs Screen Hub as two systemd services on Debian, Ubuntu or Raspberry Pi OS (64-bit).
# Run from a clone of the repo:  sudo sh local/install.sh
# Run it again after "git pull" to update; your settings in /etc/screenhub are kept.
set -eu

[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
src=$(cd "$(dirname "$0")/.." && pwd)
app=/opt/screenhub
conf=/etc/screenhub

apt-get update
apt-get install -y python3 python3-venv ffmpeg libatomic1 fonts-dejavu-core fonts-noto-color-emoji

id screenhub >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin screenhub

install -d -m 755 "$app" "$conf"
install -m 644 "$src/hub.py" "$src/render.py" "$src/page.html" "$app/"

[ -x "$app/venv/bin/python" ] || python3 -m venv "$app/venv"
"$app/venv/bin/pip" install -q "pillow>=10.1" playwright==1.66.0
# Chromium, plus the system libraries it needs
PLAYWRIGHT_BROWSERS_PATH="$app/browsers" "$app/venv/bin/playwright" install --with-deps chromium
chmod -R a+rX "$app"

[ -f "$conf/screenhub.env" ] || install -m 644 "$src/local/screenhub.env.example" "$conf/screenhub.env"

install -m 644 "$src/local/screenhub.service" "$src/local/screenhub-render.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable screenhub-render screenhub
systemctl restart screenhub-render

if cmp -s "$src/local/screenhub.env.example" "$conf/screenhub.env"; then
    echo
    echo "Installed. Now put your TVs and this computer's address in $conf/screenhub.env, then run:"
    echo "  sudo systemctl restart screenhub"
else
    systemctl restart screenhub
    echo
    echo "Installed and started."
fi
