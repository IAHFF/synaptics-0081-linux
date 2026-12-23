#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run as root: sudo $0"
    exit 1
fi

SRC_ROOT="$(cd "$(dirname "$0")" && pwd)"
OPT_DIR="/opt/synaptics-0081"
VAR_DIR="/var/lib/synaptics-0081"

echo "[1/7] Installing system dependencies..."
apt-get update
apt-get install -y \
    git fprintd libpam-fprintd \
    python3-dbus python3-gi python3-usb python3-cryptography \
    python3-opencv python3-numpy

echo "[2/7] Preparing python-validity with 06cb:0081 patch..."
mkdir -p "$OPT_DIR" "$VAR_DIR/templates"
cp -r "$SRC_ROOT/synaptics_0081" "$OPT_DIR/"

if [[ ! -d "$OPT_DIR/python-validity" ]]; then
    git clone --depth 1 https://github.com/uunicorn/python-validity.git "$OPT_DIR/python-validity"
    git -C "$OPT_DIR/python-validity" apply "$SRC_ROOT/python-validity-0081.patch"
fi

chmod 700 "$VAR_DIR/templates"

echo "[3/7] Installing CLI wrapper /usr/local/bin/synaptics-0081-cli..."
cat >/usr/local/bin/synaptics-0081-cli <<'EOF'
#!/usr/bin/env bash
export PYTHONPATH="/opt/synaptics-0081:${PYTHONPATH:-}"
exec python3 -m synaptics_0081.cli "$@"
EOF
chmod 755 /usr/local/bin/synaptics-0081-cli

echo "[4/7] Installing udev rule for 06cb:0081..."
cat >/etc/udev/rules.d/99-synaptics-06cb-0081.rules <<'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="06cb", ATTR{idProduct}=="0081", MODE="0660", GROUP="plugdev"
EOF
udevadm control --reload-rules
udevadm trigger -s usb -a idVendor=06cb -a idProduct=0081 || true

echo "[5/7] Pairing sensor (if not already paired)..."
if [[ ! -f "$VAR_DIR/linux_tls_flash.bin" ]]; then
    echo "No existing $VAR_DIR/linux_tls_flash.bin found; running one-time factory reset & Linux TLS pairing..."
    PYTHONPATH="$OPT_DIR" SYNAPTICS_0081_DATA="$VAR_DIR" python3 -m synaptics_0081.pair
else
    echo "Existing $VAR_DIR/linux_tls_flash.bin found; skipping pairing."
fi
chmod 600 "$VAR_DIR/linux_tls_flash.bin"

echo "[6/7] Configuring D-Bus and systemd service (replacing stock fprintd)..."
systemctl stop fprintd.service 2>/dev/null || true
systemctl mask fprintd.service 2>/dev/null || true

cat >/etc/systemd/system/synaptics-0081-fprintd.service <<'EOF'
[Unit]
Description=Synaptics 06cb:0081 Fingerprint Authentication Daemon (net.reactivated.Fprint)
After=dbus.service

[Service]
Type=dbus
BusName=net.reactivated.Fprint
Environment=PYTHONPATH=/opt/synaptics-0081
Environment=SYNAPTICS_0081_DATA=/var/lib/synaptics-0081
ExecStart=/usr/bin/python3 -m synaptics_0081.fprintd_service
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat >/usr/share/dbus-1/system-services/net.reactivated.Fprint.service <<'EOF'
[D-BUS Service]
Name=net.reactivated.Fprint
Exec=/bin/false
User=root
SystemdService=synaptics-0081-fprintd.service
EOF

echo "[7/7] Enabling and starting synaptics-0081-fprintd.service..."
systemctl daemon-reload
systemctl enable --now synaptics-0081-fprintd.service
systemctl status --no-pager synaptics-0081-fprintd.service || true

echo ""
echo "=========================================================="
echo "Installation complete!"
echo "Next steps:"
echo "  1. Enroll a finger:   fprintd-enroll"
echo "  2. Test verify:       fprintd-verify"
echo "  3. Enable PAM auth:   sudo pam-auth-update"
echo "     (check 'Fingerprint authentication')"
echo "=========================================================="
