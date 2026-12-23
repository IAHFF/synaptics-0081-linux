#!/usr/bin/env python3
"""
Drop-in net.reactivated.Fprint D-Bus daemon for Synaptics 06cb:0081.
Compatible with standard fprintd-enroll, fprintd-verify, fprintd-list,
fprintd-delete, and libpam-fprintd (sudo, LightDM, Xfce lock screen).
"""
import logging
import os
import pwd
import subprocess
import sys
import threading
import time
from typing import List, Optional

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from .device import Synaptics0081Device
from .matcher import TemplateStore, extract_features

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("synaptics_0081.fprintd")

BUS_NAME = "net.reactivated.Fprint"
MANAGER_PATH = "/net/reactivated/Fprint/Manager"
DEVICE_PATH = "/net/reactivated/Fprint/Device/0"
MANAGER_IFACE = "net.reactivated.Fprint.Manager"
DEVICE_IFACE = "net.reactivated.Fprint.Device"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

DATA_DIR = os.environ.get("SYNAPTICS_0081_DATA", "/var/lib/synaptics-0081")
NUM_ENROLL_STAGES = 5
FAIL_SOUND = "/usr/share/sounds/freedesktop/stereo/bell.oga"


def _play_fail_sound(username: str) -> None:
    """Play a subtle non-blocking failure sound in the user's audio session."""
    if not os.path.isfile(FAIL_SOUND):
        return
    try:
        pw = pwd.getpwnam(username)
        runtime_dir = f"/run/user/{pw.pw_uid}"
        if not os.path.isdir(runtime_dir):
            return
        env = {
            "XDG_RUNTIME_DIR": runtime_dir,
            "PULSE_RUNTIME_PATH": os.path.join(runtime_dir, "pulse"),
        }
        subprocess.Popen(
            ["/usr/bin/paplay", FAIL_SOUND],
            env=env,
            user=pw.pw_uid,
            group=pw.pw_gid,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log.debug("Could not play fail sound: %s", e)


class FprintError(dbus.DBusException):
    def __init__(self, name: str, msg: str):
        super().__init__(msg)
        self._dbus_error_name = f"net.reactivated.Fprint.Error.{name}"


class FprintDevice(dbus.service.Object):
    def __init__(self, bus: dbus.SystemBus):
        super().__init__(bus, DEVICE_PATH)
        self._bus = bus
        self._dev = Synaptics0081Device(
            tls_flash_path=os.path.join(DATA_DIR, "linux_tls_flash.bin"),
            bg_path=os.path.join(DATA_DIR, "bg_frame.bin"),
        )
        self._store = TemplateStore(os.path.join(DATA_DIR, "templates"))
        self._claimed_by: Optional[str] = None
        self._claimed_user: Optional[str] = None
        self._worker: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._finger_present = False
        self._finger_needed = False
        # Auto-release device if claiming client disconnects (e.g. Ctrl+C or PAM exit)
        bus.add_signal_receiver(
            self._on_name_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus",
        )

    def _on_name_owner_changed(self, name, old_owner, new_owner):
        if self._claimed_by and old_owner == self._claimed_by and not new_owner:
            log.info("Claiming client %s disconnected; auto-releasing device", old_owner)
            self._stop_worker()
            self._dev.close()
            self._claimed_by = None
            self._claimed_user = None

    def _resolve_username(self, username: str, sender: str) -> str:
        if username:
            return str(username)
        uid = self._bus.get_unix_user(sender)
        return pwd.getpwuid(uid).pw_name

    def _set_props(self, finger_present: Optional[bool] = None, finger_needed: Optional[bool] = None):
        changed = {}
        if finger_present is not None and finger_present != self._finger_present:
            self._finger_present = finger_present
            changed["finger-present"] = dbus.Boolean(finger_present)
        if finger_needed is not None and finger_needed != self._finger_needed:
            self._finger_needed = finger_needed
            changed["finger-needed"] = dbus.Boolean(finger_needed)
        if changed:
            GLib.idle_add(self.PropertiesChanged, DEVICE_IFACE, changed, dbus.Array([], signature="s"))

    def _stop_worker(self):
        self._cancel.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=3.0)
        self._worker = None
        self._set_props(finger_present=False, finger_needed=False)

    # --- org.freedesktop.DBus.Properties ---
    def _all_props(self):
        return {
            "name": dbus.String("Synaptics 06cb:0081 (57K0)"),
            "num-enroll-stages": dbus.Int32(NUM_ENROLL_STAGES),
            "scan-type": dbus.String("press"),
            "finger-present": dbus.Boolean(self._finger_present),
            "finger-needed": dbus.Boolean(self._finger_needed),
        }

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, iface, prop):
        if iface != DEVICE_IFACE:
            raise FprintError("Invalid", f"Unknown interface {iface}")
        props = self._all_props()
        if prop not in props:
            raise FprintError("Invalid", f"Unknown property {prop}")
        return props[prop]

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        if iface != DEVICE_IFACE:
            raise FprintError("Invalid", f"Unknown interface {iface}")
        return self._all_props()

    @dbus.service.signal(PROPS_IFACE, signature="sa{sv}as")
    def PropertiesChanged(self, iface, changed, invalidated):
        pass

    # --- net.reactivated.Fprint.Device Signals ---
    @dbus.service.signal(DEVICE_IFACE, signature="s")
    def VerifyFingerSelected(self, finger_name):
        pass

    @dbus.service.signal(DEVICE_IFACE, signature="sb")
    def VerifyStatus(self, result, done):
        pass

    @dbus.service.signal(DEVICE_IFACE, signature="sb")
    def EnrollStatus(self, result, done):
        pass

    # --- net.reactivated.Fprint.Device Methods ---
    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="as", sender_keyword="sender")
    def ListEnrolledFingers(self, username, sender=None):
        user = self._resolve_username(username, sender)
        fingers = self._store.list_fingers(user)
        if not fingers:
            raise FprintError("NoEnrolledPrints", f"User {user} has no enrolled prints")
        return dbus.Array(fingers, signature="s")

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def DeleteEnrolledFingers(self, username, sender=None):
        user = self._resolve_username(username, sender)
        self._store.delete_all_fingers(user)

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def DeleteEnrolledFingers2(self, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        self._store.delete_all_fingers(self._claimed_user)

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def DeleteEnrolledFinger(self, finger_name, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        self._store.delete_finger(self._claimed_user, str(finger_name))

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def Claim(self, username, sender=None):
        if self._claimed_by is not None and self._claimed_by != sender:
            if not self._bus.name_has_owner(self._claimed_by):
                log.info("Stale claim owner %s is gone; auto-releasing", self._claimed_by)
                self._stop_worker()
                self._dev.close()
                self._claimed_by = None
                self._claimed_user = None
            else:
                raise FprintError("AlreadyInUse", "Device is already claimed")
        user = self._resolve_username(username, sender)
        log.info("Claim(user=%s, sender=%s)", user, sender)
        try:
            self._dev.open()
        except Exception as e:
            log.exception("Failed to open sensor")
            raise FprintError("Internal", f"Failed to open sensor: {e}")
        self._claimed_by = sender
        self._claimed_user = user

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def Release(self, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        log.info("Release(sender=%s)", sender)
        self._stop_worker()
        self._dev.close()
        self._claimed_by = None
        self._claimed_user = None

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def EnrollStart(self, finger_name, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        self._stop_worker()
        self._cancel.clear()
        fname = str(finger_name) or "right-index-finger"
        user = self._claimed_user
        log.info("EnrollStart(user=%s, finger=%s)", user, fname)
        self._worker = threading.Thread(target=self._enroll_loop, args=(user, fname), daemon=True)
        self._worker.start()

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def EnrollStop(self, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        log.info("EnrollStop()")
        self._stop_worker()

    @dbus.service.method(DEVICE_IFACE, in_signature="s", out_signature="", sender_keyword="sender")
    def VerifyStart(self, finger_name, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        user = self._claimed_user
        fname = str(finger_name) or "any"
        fingers = self._store.list_fingers(user)
        if not fingers:
            raise FprintError("NoEnrolledPrints", f"User {user} has no enrolled prints")
        self._stop_worker()
        self._cancel.clear()
        log.info("VerifyStart(user=%s, finger=%s)", user, fname)
        selected = fname if fname != "any" else fingers[0]
        GLib.idle_add(self.VerifyFingerSelected, selected)
        self._worker = threading.Thread(target=self._verify_loop, args=(user, fname), daemon=True)
        self._worker.start()

    @dbus.service.method(DEVICE_IFACE, in_signature="", out_signature="", sender_keyword="sender")
    def VerifyStop(self, sender=None):
        if self._claimed_by != sender:
            raise FprintError("ClaimDevice", "Device is not claimed by caller")
        log.info("VerifyStop()")
        self._stop_worker()

    def _enroll_loop(self, user: str, fname: str):
        samples: List[bytes] = []
        try:
            while len(samples) < NUM_ENROLL_STAGES and not self._cancel.is_set():
                self._set_props(finger_present=False, finger_needed=True)
                img = self._dev.wait_for_finger(
                    cancel_event=self._cancel,
                    timeout=60.0,
                    on_finger_present=lambda: self._set_props(finger_present=True),
                )
                if self._cancel.is_set():
                    return
                if img is None:
                    GLib.idle_add(self.EnrollStatus, "enroll-unknown-error", True)
                    return

                pts, desc = extract_features(img)
                if desc is None or len(pts) < 12:
                    log.info("Enroll retry: low keypoints (%d)", len(pts))
                    GLib.idle_add(self.EnrollStatus, "enroll-retry-scan", False)
                else:
                    samples.append(img)
                    log.info("Enroll stage %d/%d captured (%d keypoints)", len(samples), NUM_ENROLL_STAGES, len(pts))
                    if len(samples) >= NUM_ENROLL_STAGES:
                        self._store.save_finger(user, fname, samples)
                        self._set_props(finger_present=False, finger_needed=False)
                        GLib.idle_add(self.EnrollStatus, "enroll-completed", True)
                        return
                    GLib.idle_add(self.EnrollStatus, "enroll-stage-passed", False)

                self._set_props(finger_needed=False)
                self._dev.wait_for_finger_lift(cancel_event=self._cancel, timeout=15.0)
                self._set_props(finger_present=False)
        except Exception as e:
            log.exception("Enroll loop error: %s", e)
            GLib.idle_add(self.EnrollStatus, "enroll-unknown-error", True)
        finally:
            self._set_props(finger_present=False, finger_needed=False)

    def _verify_loop(self, user: str, fname: str):
        try:
            self._set_props(finger_present=False, finger_needed=True)
            img = self._dev.wait_for_finger(
                cancel_event=self._cancel,
                timeout=30.0,
                on_finger_present=lambda: self._set_props(finger_present=True),
            )
            if self._cancel.is_set():
                return
            if img is None:
                GLib.idle_add(self.VerifyStatus, "verify-unknown-error", True)
                return

            matched, best_finger, score = self._store.verify(user, img, fname)
            log.info("Verify result: matched=%s best=%s score=%d", matched, best_finger, score)
            if not matched:
                _play_fail_sound(user)
            self._set_props(finger_present=False, finger_needed=False)
            GLib.idle_add(self.VerifyStatus, "verify-match" if matched else "verify-no-match", True)
        except Exception as e:
            log.exception("Verify loop error: %s", e)
            GLib.idle_add(self.VerifyStatus, "verify-unknown-error", True)
        finally:
            self._set_props(finger_present=False, finger_needed=False)


class FprintManager(dbus.service.Object):
    def __init__(self, bus: dbus.SystemBus, device: FprintDevice):
        super().__init__(bus, MANAGER_PATH)
        self._device = device

    @dbus.service.method(MANAGER_IFACE, in_signature="", out_signature="ao")
    def GetDevices(self):
        return dbus.Array([dbus.ObjectPath(DEVICE_PATH)], signature="o")

    @dbus.service.method(MANAGER_IFACE, in_signature="", out_signature="o")
    def GetDefaultDevice(self):
        return dbus.ObjectPath(DEVICE_PATH)


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    bus_name = dbus.service.BusName(BUS_NAME, bus)
    dev = FprintDevice(bus)
    mgr = FprintManager(bus, dev)
    log.info("synaptics-0081-fprintd D-Bus service listening on %s", BUS_NAME)
    loop = GLib.MainLoop()
    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        dev._stop_worker()
        dev._dev.close()


if __name__ == "__main__":
    main()
