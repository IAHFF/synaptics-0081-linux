#!/usr/bin/env python3
"""
Strictly READ-ONLY USB probe for Synaptics 06cb:0081.
Sends only non-destructive query commands (0x01 RomInfo, 0x19 status,
0x4302 fwext header, 0x75 identify_sensor) via libusb-1.0 (ctypes).
Does NOT write, erase, or reset flash.
"""
import ctypes
import ctypes.util
import datetime
import struct
import sys
from binascii import hexlify

VID = 0x06CB
PID = 0x0081
EP_OUT = 0x01
EP_IN = 0x81
TIMEOUT_MS = 3000

libname = ctypes.util.find_library("usb-1.0")
if not libname:
    sys.exit("ERROR: libusb-1.0 not found")

lib = ctypes.CDLL(libname)
lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
lib.libusb_init.restype = ctypes.c_int

lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p

lib.libusb_set_configuration.argtypes = [ctypes.c_void_p, ctypes.c_int]
lib.libusb_set_configuration.restype = ctypes.c_int

lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
lib.libusb_claim_interface.restype = ctypes.c_int

lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
lib.libusb_release_interface.restype = ctypes.c_int

lib.libusb_bulk_transfer.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint8,
    ctypes.c_char_p,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_int),
    ctypes.c_uint,
]
lib.libusb_bulk_transfer.restype = ctypes.c_int

lib.libusb_close.argtypes = [ctypes.c_void_p]
lib.libusb_exit.argtypes = [ctypes.c_void_p]
lib.libusb_strerror.argtypes = [ctypes.c_int]
lib.libusb_strerror.restype = ctypes.c_char_p


def err_str(rc: int) -> str:
    return lib.libusb_strerror(rc).decode("utf-8", errors="replace")


def send_cmd(handle, payload: bytes, name: str):
    print(f"\n--- [{name}] TX ({len(payload)}B): {hexlify(payload).decode()} ---")
    transferred = ctypes.c_int(0)
    buf_out = ctypes.create_string_buffer(payload, len(payload))
    rc = lib.libusb_bulk_transfer(handle, EP_OUT, buf_out, len(payload), ctypes.byref(transferred), TIMEOUT_MS)
    if rc != 0:
        print(f"  TX failed: {rc} ({err_str(rc)})")
        return None

    buf_in = ctypes.create_string_buffer(4096)
    rc = lib.libusb_bulk_transfer(handle, EP_IN, buf_in, 4096, ctypes.byref(transferred), TIMEOUT_MS)
    if rc != 0:
        print(f"  RX failed: {rc} ({err_str(rc)})")
        return None

    resp = buf_in.raw[: transferred.value]
    print(f"  RX ({len(resp)}B): {hexlify(resp).decode()}")
    if len(resp) >= 2:
        status, = struct.unpack("<H", resp[:2])
        print(f"  Status: 0x{status:04x} ({'OK' if status == 0 else 'NON-ZERO'})")
    return resp


def main():
    ctx = ctypes.c_void_p()
    rc = lib.libusb_init(ctypes.byref(ctx))
    if rc != 0:
        sys.exit(f"libusb_init failed: {rc} ({err_str(rc)})")

    handle = lib.libusb_open_device_with_vid_pid(ctx, VID, PID)
    if not handle:
        lib.libusb_exit(ctx)
        sys.exit(
            f"Cannot open {VID:04x}:{PID:04x}. Permission denied or device missing.\n"
            "Please add a udev rule or run with sudo."
        )

    try:
        rc = lib.libusb_claim_interface(handle, 0)
        if rc != 0:
            print(f"claim_interface(0) failed: {rc} ({err_str(rc)})")
            return

        # 1. 0x01: RomInfo.get()
        rsp = send_cmd(handle, b"\x01", "0x01 RomInfo")
        if rsp and len(rsp) >= 18 and struct.unpack("<H", rsp[:2])[0] == 0:
            ts, build, major, minor, product, u1 = struct.unpack("<LLBBxBxxxB", rsp[2:18])
            dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            print(f"  Decoded RomInfo: timestamp={ts} ({dt}), build={build}, major={major}, minor={minor}, product=0x{product:02x} ({product}), u1=0x{u1:02x}")
            if len(rsp) > 18:
                print(f"  Extra bytes ({len(rsp)-18}B): {hexlify(rsp[18:]).decode()}")

        # 2. 0x19: Init/state query
        send_cmd(handle, b"\x19", "0x19 Query")

        # 3. 0x43 0x02: fwext partition info
        rsp43 = send_cmd(handle, b"\x43\x02", "0x4302 FwExt Info")
        if rsp43 and len(rsp43) >= 6 and struct.unpack("<H", rsp43[:2])[0] == 0:
            fw_ts, = struct.unpack("<L", rsp43[2:6])
            try:
                dt = datetime.datetime.fromtimestamp(fw_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            except Exception:
                dt = "invalid"
            print(f"  FwExt possible timestamp: 0x{fw_ts:08x} ({dt})")

        # 4. 0x75: identify_sensor (may require TLS on some models, safe read-only query)
        rsp75 = send_cmd(handle, b"\x75", "0x75 Identify Sensor")
        if rsp75 and len(rsp75) >= 10 and struct.unpack("<H", rsp75[:2])[0] == 0:
            zeroes, minor, major = struct.unpack("<LHH", rsp75[2:10])
            print(f"  Sensor ID: zeroes={zeroes}, major=0x{major:04x}, minor=0x{minor:04x}")

        lib.libusb_release_interface(handle, 0)
    finally:
        lib.libusb_close(handle)
        lib.libusb_exit(ctx)


if __name__ == "__main__":
    main()
