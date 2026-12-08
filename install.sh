#!/usr/bin/env bash
# brewd installer for Raspberry Pi OS (Bookworm). Run from the unzipped brewd folder:
#   bash install.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
USER_NAME="$(id -un)"
ENV_FILE="$DIR/brewd.env"

echo "==> system packages"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv sqlite3 bluez
sudo usermod -aG bluetooth "$USER_NAME"

echo "==> python venv"
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --upgrade pip
"$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"

if [ ! -f "$ENV_FILE" ]; then
  echo "==> generating token"
  cat > "$ENV_FILE" <<EOF
BREWD_TOKEN=$(openssl rand -hex 24)
BREWD_DB=$DIR/brews.db
# set after enabling Tailscale Funnel, e.g. mypi.tail1234.ts.net
BREWD_PUBLIC_HOST=
# optional: pin your scale if there are several, e.g. AA:BB:CC:DD:EE:FF
BREWD_SCALE_ADDRESS=
# housekeeping: days before an unreferenced library row (a typo, a coffee never brewed) is
# swept. Never touches brews, recipes, or anything with details you typed. 0 turns it off.
BREWD_RETENTION_DAYS=15
EOF
  chmod 600 "$ENV_FILE"
fi

echo "==> systemd service"
sudo tee /etc/systemd/system/brewd.service >/dev/null <<EOF
[Unit]
Description=brewd - Bookoo brew logger + MCP server
After=bluetooth.target network-online.target
Wants=bluetooth.target

[Service]
User=$USER_NAME
WorkingDirectory=$DIR
EnvironmentFile=$ENV_FILE
ExecStart=$DIR/.venv/bin/python $DIR/brewd.py --host 127.0.0.1 --port 8765
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

echo "==> nightly backup (keeps 14 days)"
mkdir -p "$DIR/backups"
CRON="15 3 * * * sqlite3 $DIR/brews.db \".backup '$DIR/backups/brews-\$(date +\\%F).db'\" && find $DIR/backups -name 'brews-*.db' -mtime +14 -delete"
( crontab -l 2>/dev/null | grep -v 'brews.db' ; echo "$CRON" ) | crontab -

sudo systemctl daemon-reload
sudo systemctl enable --now brewd
sleep 3
systemctl --no-pager --lines=5 status brewd || true
echo
echo "Health check:"; curl -s localhost:8765/health; echo
echo
echo "Your token (paste into Claude later):"
grep BREWD_TOKEN "$ENV_FILE" | cut -d= -f2
