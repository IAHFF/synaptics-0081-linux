#!/usr/bin/env python3
"""
One-time factory reset and Linux TLS 1.2 pairing utility for Synaptics 06cb:0081.
Generates a local `linux_tls_flash.bin` file containing the paired ECDSA keypair,
client certificate, and sensor ECDH public key.
"""
import argparse
import logging
import os
import sys
import time

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
for _cand in [
    os.path.join(_THIS_DIR, "..", "python-validity"),
    "/opt/synaptics-0081/python-validity",
]:
    _cand = os.path.abspath(_cand)
    if os.path.isdir(_cand) and _cand not in sys.path:
        sys.path.insert(0, _cand)

from validitysensor.blobs import reset_blob
from validitysensor.flash import call_cleanups, get_flash_info
from validitysensor.init_flash import (
    RomInfo,
    crypto_backend,
    ec,
    encrypt_key,
    flash_layout_hardcoded_0090,
    partition_flash,
    unhex,
)
from validitysensor.sensor import RebootException, factory_reset, reboot
from validitysensor.tls import tls
from validitysensor.usb import usb
from validitysensor.util import assert_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("synaptics_0081.pair")

DEFAULT_OUT = os.path.join(
    os.environ.get("SYNAPTICS_0081_DATA", "/var/lib/synaptics-0081"),
    "linux_tls_flash.bin",
)


def pair_device(out_path: str, hwkey_product: str = "VirtualBox", hwkey_serial: str = "0") -> None:
    log.info("Opening Synaptics 06cb:0081 for factory reset...")
    usb.open(0x06CB, 0x0081)
    try:
        factory_reset()
    except RebootException:
        log.info("Factory reset complete; sensor rebooting...")
    usb.close()
    time.sleep(3.0)

    log.info("Re-opening sensor for unsigned 5-partition format and TLS pairing...")
    usb.open(0x06CB, 0x0081)
    info = get_flash_info()
    assert_status(usb.cmd(reset_blob))

    skey = ec.generate_private_key(ec.SECP256R1(), crypto_backend)
    snums = skey.private_numbers()

    # ROM 6.7.164 predates signed partition tables: pass signature=b""
    partition_flash(info, flash_layout_hardcoded_0090, b"", snums.public_numbers)
    RomInfo.get()

    rsp = usb.cmd(unhex("50"))
    assert_status(rsp)
    call_cleanups()
    rsp = rsp[2:]

    tls.set_hwkey(hwkey_product, hwkey_serial)
    tls.handle_ecdh(rsp[-400:])
    tls.handle_priv(encrypt_key(snums.private_value, snums.public_numbers))

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(tls.make_tls_flash())
    os.chmod(out_path, 0o600)
    log.info("Saved Linux TLS pairing data to %s", out_path)

    try:
        reboot()
    except RebootException:
        pass
    usb.close()
    time.sleep(3.0)

    # Verify TLS 1.2 session opens cleanly after reboot
    log.info("Verifying TLS 1.2 handshake after reboot...")
    usb.open(0x06CB, 0x0081)
    usb.send_init()
    tls.set_hwkey(hwkey_product, hwkey_serial)
    tls.parse_tls_flash(open(out_path, "rb").read())
    tls.open()
    log.info("SUCCESS! TLS 1.2 session verified on 06cb:0081.")
    try:
        reboot()
    except RebootException:
        pass
    usb.close()


def main():
    parser = argparse.ArgumentParser(description="Factory-reset and pair Synaptics 06cb:0081 for Linux")
    parser.add_argument("-o", "--output", default=DEFAULT_OUT, help=f"Output TLS flash path (default: {DEFAULT_OUT})")
    args = parser.parse_args()
    pair_device(args.output)


if __name__ == "__main__":
    main()
