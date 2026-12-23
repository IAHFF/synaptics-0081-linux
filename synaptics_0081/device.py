"""
Core USB/TLS 1.2 capture driver for Synaptics 06cb:0081 (57K0 FM-3297-005).
"""
import logging
import os
import struct
import sys
import threading
import time
import zlib
from typing import Callable, Optional, Tuple

# Ensure bundled/sibling python-validity is importable
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
for _cand in [
    os.path.join(_THIS_DIR, "..", "python-validity"),
    os.path.join(_THIS_DIR, "..", "..", "python-validity"),
    "/opt/synaptics-0081/python-validity",
]:
    _cand = os.path.abspath(_cand)
    if os.path.isdir(_cand) and _cand not in sys.path:
        sys.path.insert(0, _cand)

from struct import pack, unpack
from validitysensor.usb import usb
from validitysensor.tls import tls
from validitysensor.sensor import (
    sensor,
    RomInfo,
    get_factory_bits,
    write_hw_reg32,
    reboot,
    RebootException,
)
from validitysensor.table_types import SensorTypeInfo, SensorCaptureProg
from validitysensor import timeslot as prg

log = logging.getLogger("synaptics_0081.device")

IMAGE_WIDTH = 112
IMAGE_HEIGHT = 112
LINE_STRIDE = 120  # 8-byte header + 112 pixels


def save_png(path: str, width: int, height: int, pixels: bytes) -> None:
    """Write an 8-bit grayscale PNG using only Python stdlib."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + pixels[y * width : (y + 1) * width] for y in range(height))
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )
    with open(path, "wb") as f:
        f.write(png)


def _frame_diff_score(frame: bytes, bg: bytes) -> Tuple[float, float]:
    """
    Compute zero-mean MAD and horizontal ridge gradient vs reference background.
    Empty sensor vs live session baseline: mad ~1.5, ridge_grad ~2.0.
    Finger pressed vs live session baseline: mad ~19+, ridge_grad ~20+.
    """
    if not bg or len(bg) != len(frame):
        return 0.0, 0.0
    d = [frame[i] - bg[i] for i in range(len(frame))]
    mean_d = sum(d) / len(d)
    mad = sum(abs(x - mean_d) for x in d[::4]) / (len(d) // 4)
    grad = 0
    cnt = 0
    for y in range(4, IMAGE_HEIGHT - 4, 2):
        row = y * IMAGE_WIDTH
        for x in range(4, IMAGE_WIDTH - 6, 2):
            grad += abs(d[row + x + 2] - d[row + x])
            cnt += 1
    return mad, grad / max(1, cnt)


def subtract_background(frame: bytes, bg: Optional[bytes]) -> bytes:
    """Subtract fixed-pattern sensor background and contrast-normalize to 0..255."""
    if not bg or len(bg) != len(frame):
        return frame
    diff = [128 + (p - b) for p, b in zip(frame, bg)]
    lo, hi = min(diff), max(diff)
    span = max(1, hi - lo)
    return bytes(max(0, min(255, int((v - lo) * 255 / span))) for v in diff)


class Synaptics0081Device:
    """Manages a persistent TLS 1.2 session with Synaptics 06cb:0081."""

    def __init__(
        self,
        tls_flash_path: str,
        bg_path: str,
        hwkey_product: str = "VirtualBox",
        hwkey_serial: str = "0",
    ):
        self.tls_flash_path = tls_flash_path
        self.bg_path = bg_path
        self.hwkey_product = hwkey_product
        self.hwkey_serial = hwkey_serial
        self._lock = threading.Lock()
        self._is_open = False
        self._capture_cmd: Optional[bytes] = None
        self.bg_frame: Optional[bytes] = None
        self._load_bg()

    def _load_bg(self) -> None:
        if os.path.isfile(self.bg_path):
            data = open(self.bg_path, "rb").read()
            if len(data) == IMAGE_WIDTH * IMAGE_HEIGHT:
                self.bg_frame = data

    def open(self) -> None:
        with self._lock:
            if self._is_open:
                return
            if not os.path.isfile(self.tls_flash_path):
                raise FileNotFoundError(f"TLS pairing file not found: {self.tls_flash_path}")

            usb.open(0x06CB, 0x0081)
            usb.send_init()
            # Use the exact hwkey used when linux_tls_flash.bin was created,
            # ensuring identical decryption whether running as user or root.
            tls.set_hwkey(self.hwkey_product, self.hwkey_serial)
            tls.parse_tls_flash(open(self.tls_flash_path, "rb").read())
            tls.open()

            # Power on sensor analog front-end (AFE)
            write_hw_reg32(0x8000205C, 7)

            rom = RomInfo.get()
            fb = get_factory_bits(0x0E00)
            prog_b5 = SensorCaptureProg.get(rom, 0x00B5, 0x18, 0x19)
            ti_b5 = SensorTypeInfo.get_by_type(0x00B5)

            base = list(prg.split_chunks(prog_b5))
            tst = None
            for c in base:
                if c[0] == 0x34:
                    tst = sensor.patch_timeslot_table(c[1], True, 2)
                    c[1] = tst

            pc1, _ = prg.find_nth_insn(tst, 6, 2)
            pc2, _ = prg.find_nth_regwrite(tst, 0x8000203C, 1)
            lu = (
                pack("<L", 2)
                + pack("<LL", 0xFF, (pc1 + 1) | 0x03000000)
                + pack("<LL", 0xFF, (pc2 + 1) | 0x03000000)
                + ti_b5.calibration_blob
                + fb[3][4:]
            )
            req_lines = IMAGE_HEIGHT * 2 + 1
            self._capture_cmd = pack("<BHH", 2, LINE_STRIDE, req_lines) + prg.merge_chunks(
                base + [[0x17, b""], [0x44, pack("<L", 1)], [0x30, lu]]
            )
            self._is_open = True
            log.info("Synaptics 06cb:0081 TLS session opened and ready")
        # Capture fresh live session baseline (eliminates thermal drift across reboots)
        try:
            self._session_bg = self.capture_raw()
        except Exception:
            self._session_bg = self.bg_frame

    def close(self) -> None:
        with self._lock:
            if not self._is_open:
                return
            try:
                reboot()
            except RebootException:
                pass
            except Exception as e:
                log.debug("Reboot on close ignored: %s", e)
            finally:
                usb.close()
                self._is_open = False
                self._capture_cmd = None

    def capture_raw(self) -> bytes:
        """Capture one 112x112 averaged grayscale frame (~43ms)."""
        with self._lock:
            if not self._is_open or self._capture_cmd is None:
                raise RuntimeError("Device not open")
            r = tls.cmd(self._capture_cmd)
            st, = unpack("<H", r[:2])
            if st != 0:
                raise RuntimeError(f"cmd_02 failed with status 0x{st:04x}")
            buf = usb.read_82()
            if not buf or len(buf) < LINE_STRIDE * (IMAGE_HEIGHT * 2 + 1):
                raise RuntimeError(f"Short EP2 IN read: {len(buf) if buf else 0} bytes")

            lines = [buf[i * LINE_STRIDE + 8 : (i + 1) * LINE_STRIDE] for i in range(IMAGE_HEIGHT * 2 + 1)]
            img = bytearray(IMAGE_WIDTH * IMAGE_HEIGHT)
            idx = 0
            for y in range(IMAGE_HEIGHT):
                l0 = lines[1 + y * 2]
                l1 = lines[1 + y * 2 + 1]
                for x in range(IMAGE_WIDTH):
                    img[idx] = (l0[x] + l1[x]) >> 1
                    idx += 1
            return bytes(img)

    def calibrate_background(self, frames: int = 3) -> bytes:
        """Capture and average empty-sensor frames to build background reference."""
        samples = [self.capture_raw() for _ in range(frames)]
        n = len(samples)
        avg = bytes(sum(s[i] for s in samples) // n for i in range(IMAGE_WIDTH * IMAGE_HEIGHT))
        os.makedirs(os.path.dirname(os.path.abspath(self.bg_path)), exist_ok=True)
        with open(self.bg_path, "wb") as f:
            f.write(avg)
        self.bg_frame = avg
        log.info("Saved background calibration (%d frames) to %s", n, self.bg_path)
        return avg

    def wait_for_finger(
        self,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 30.0,
        mad_threshold: float = 8.0,
        grad_threshold: float = 8.0,
        poll_interval: float = 0.08,
        on_finger_present: Optional[Callable[[], None]] = None,
    ) -> Optional[bytes]:
        """
        Poll sensor until a finger is placed and stabilized, then return
        background-subtracted 112x112 image. Returns None if cancelled or timed out.
        """
        ref_bg = getattr(self, "_session_bg", None) or self.bg_frame
        if ref_bg is None:
            ref_bg = self.calibrate_background(2)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                return None
            frame = self.capture_raw()
            mad, grad = _frame_diff_score(frame, ref_bg)
            if mad >= mad_threshold and grad >= grad_threshold:
                if on_finger_present:
                    on_finger_present()
                # Wait briefly (~120ms) for finger pressure to stabilize, capture best of 2
                time.sleep(0.12)
                f1 = self.capture_raw()
                m1, _ = _frame_diff_score(f1, ref_bg)
                best = f1 if m1 >= mad else frame
                return subtract_background(best, ref_bg)
            time.sleep(poll_interval)
        return None

    def wait_for_finger_lift(
        self,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 10.0,
        mad_threshold: float = 4.5,
        grad_threshold: float = 5.0,
        poll_interval: float = 0.08,
    ) -> bool:
        """Wait until finger is removed from sensor."""
        ref_bg = getattr(self, "_session_bg", None) or self.bg_frame
        if ref_bg is None:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                return False
            frame = self.capture_raw()
            mad, grad = _frame_diff_score(frame, ref_bg)
            if mad < mad_threshold and grad < grad_threshold:
                return True
            time.sleep(poll_interval)
        return False
