# Synaptics `06cb:0081` Linux Fingerprint Driver & `fprintd` Daemon

A working Linux userspace driver, Match-On-Host matcher, and drop-in `net.reactivated.Fprint` D-Bus daemon for the **Synaptics `06cb:0081`** (Metallica ROM `6.7.164`, `57K0 FM-3297-005` / `0x0c6d`) USB fingerprint sensor found in Lenovo V330 / Yoga / IdeaPad laptops.

Tested on **Debian 13 (Trixie)** with `fprintd-enroll`, `fprintd-verify`, `sudo`, and `xfce4-screensaver` (`libpam-fprintd`).

## Why `06cb:0081` Didn't Work Before

- **Wrong signed blobs (`04be`)**: `06cb:0081` uses the 485-byte `blobs_90` blobs (`init_hardcoded` / `reset_blob`), **not** `blobs_9a`.
- **Unsigned partition table (`04af`)**: ROM `6.7.164` predates signed partition tables (`0x4f` must be called with `signature = b""`).
- **Match-On-Host (no `.xpfwext`)**: `06cb:0081` does not use `.xpfwext` Match-On-Chip firmware. After establishing TLS 1.2 and enabling the analog front-end (`0x8000205c = 7`), it streams `112×112` capacitive fingerprint images over EP2 IN (`0x82`) at ~23 FPS (43 ms/frame) using the `57K0` (`0x00b5`) capture program with inline `0x03000000` (`0x30`) line updates.

See [REVERSE_ENGINEERING_REPORT.md](./REVERSE_ENGINEERING_REPORT.md) for the full technical write-up.

## Quick Install (Debian / Ubuntu)

> **Warning**: The one-time pairing step performs a factory reset of the sensor's internal Flash (clearing any old Windows Hello pairing data).

```bash
chmod +x ./install.sh
sudo ./install.sh
```

`install.sh` automatically:
1. Installs dependencies (`fprintd`, `libpam-fprintd`, `python3-opencv`, `python3-dbus`, `python3-usb`, `python3-cryptography`, etc.).
2. Clones [`uunicorn/python-validity`](https://github.com/uunicorn/python-validity) and applies [`python-validity-0081.patch`](./python-validity-0081.patch).
3. Runs one-time factory reset & Linux TLS 1.2 pairing (`synaptics_0081.pair`) and saves the host pairing file to `/var/lib/synaptics-0081/linux_tls_flash.bin` (`0600`).
4. Masks stock `fprintd.service` and enables `synaptics-0081-fprintd.service` implementing `net.reactivated.Fprint`.

## Usage

```bash
# Enroll fingers (5 presses each)
fprintd-enroll
fprintd-enroll -f left-index-finger

# Verify fingerprint
fprintd-verify

# Enable PAM fingerprint auth for sudo & lock screen
sudo pam-auth-update
# Check "Fingerprint authentication"

# Test sudo
sudo -k && sudo id
```

### Standalone CLI

```bash
synaptics-0081-cli capture fp.png
synaptics-0081-cli enroll right-index-finger
synaptics-0081-cli verify
synaptics-0081-cli list
```

### Read-Only Diagnostic Probe

To inspect your `06cb:0081` sensor without modifying Flash:

```bash
sudo python3 tools/probe_readonly.py
```

## Notes & Tips

- **Xfce lock screen**: `xfce4-screensaver` displays the PAM fingerprint prompt automatically on wake and works much more smoothly than `light-locker` / LightDM.
- **Retry count**: By default Debian sets `max-tries=1 timeout=10` in `/etc/pam.d/common-auth`. You can increase it to `max-tries=3 timeout=20` for a smoother experience.
- **Matching sensitivity**: Tune `MIN_INLIERS_MATCH` (default `10`) in `/opt/synaptics-0081/synaptics_0081/matcher.py` and restart `synaptics-0081-fprintd.service`.

## Credits

Built upon protocol groundwork from [`nmikhailov/Validity90`](https://github.com/nmikhailov/Validity90) and [`uunicorn/python-validity`](https://github.com/uunicorn/python-validity).
