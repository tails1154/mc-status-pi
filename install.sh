#!/usr/bin/env bash
# Install script for the Minecraft Server Status device (run ON the Pi).
#   sudo ./install.sh
set -Eeuo pipefail

INSTALL_DIR="/opt/mc-status"
SERVICE="/etc/systemd/system/mcstatus.service"
ENV_FILE="/etc/mcstatus.env"
USER_HOME="$(eval echo ~$(stat -c %U /dev/console 2>/dev/null || echo pi))"

say()  { printf '\033[1;32m%s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }

(( EUID == 0 )) || die "Run with: sudo ./install.sh"

echo "══ Minecraft Server Status Device Installer ══"

# ── deps ────────────────────────────────────────────────────────────────────
say "Installing dependencies..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-pip openssh-client
pip3 install --break-system-packages -q paho-mqtt RPi.GPIO 2>/dev/null || \
  pip3 install -q paho-mqtt RPi.GPIO

# ── files ───────────────────────────────────────────────────────────────────
mkdir -p "$INSTALL_DIR"
cp mcstatus.py "$INSTALL_DIR/"
chmod +x "$INSTALL_DIR/mcstatus.py"
cp mcstatus.service "$SERVICE"

# ── env config ──────────────────────────────────────────────────────────────
if [ ! -f "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<EOF
# Minecraft server (RCON)
RCON_HOST=192.168.0.100
RCON_PORT=1155
RCON_PASS=tails1154gamingiscool
# Reboot via SSH to the server host
SSH_HOST=192.168.0.100
SSH_USER=tails1154
SSH_KEY=/home/tails1154/.ssh/id_ecdsa_mc
REBOOT_CMD=systemctl --user restart ecraft.service
# HA MQTT
MQTT_HOST=192.168.0.149
MQTT_PORT=1883
MQTT_USER=serverstatus
MQTT_PASS=serverstatus
# GPIO pins (BCM)
PIN_LED=17
PIN_BUZZER=22
PIN_BUTTON=27
EOF
  chmod 600 "$ENV_FILE"
  say "Created $ENV_FILE — edit if your pins differ"
fi

# ── SSH key for reboot ──────────────────────────────────────────────────────
if [ ! -f "$USER_HOME/.ssh/id_ecdsa_mc" ]; then
  mkdir -p "$USER_HOME/.ssh"
  ssh-keygen -t ecdsa -N "" -f "$USER_HOME/.ssh/id_ecdsa_mc" -C "mcstatus-pi" >/dev/null
fi
say "SSH public key (add to the server host's authorized_keys):"
cat "$USER_HOME/.ssh/id_ecdsa_mc.pub"

# ── enable ──────────────────────────────────────────────────────────────────
systemctl daemon-reload
systemctl enable --now mcstatus.service
say "✓ Service installed & started"
say "Check: journalctl -u mcstatus.service -f"
