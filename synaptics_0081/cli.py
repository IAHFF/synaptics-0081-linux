#!/usr/bin/env python3
"""
Standalone CLI tool for Synaptics 06cb:0081 fingerprint capture, enrollment, and verification.
"""
import argparse
import getpass
import os
import sys

from .device import IMAGE_HEIGHT, IMAGE_WIDTH, Synaptics0081Device, save_png

DEFAULT_DATA_DIR = os.environ.get("SYNAPTICS_0081_DATA", "/var/lib/synaptics-0081")


def make_device(data_dir: str) -> Synaptics0081Device:
    return Synaptics0081Device(
        tls_flash_path=os.path.join(data_dir, "linux_tls_flash.bin"),
        bg_path=os.path.join(data_dir, "bg_frame.bin"),
    )


def main():
    parser = argparse.ArgumentParser(description="Synaptics 06cb:0081 Linux fingerprint tool")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="Directory with linux_tls_flash.bin and templates")
    parser.add_argument("--user", default=getpass.getuser(), help="Username for template store")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("calibrate", help="Calibrate empty-sensor background frame (keep finger OFF)")

    p_cap = sub.add_parser("capture", help="Wait for finger press and save grayscale PNG")
    p_cap.add_argument("output", nargs="?", default="captured_fp.png")

    p_enr = sub.add_parser("enroll", help="Enroll a finger (5 presses)")
    p_enr.add_argument("finger", nargs="?", default="right-index-finger")
    p_enr.add_argument("--stages", type=int, default=5)

    p_ver = sub.add_parser("verify", help="Verify a finger against enrolled templates")
    p_ver.add_argument("finger", nargs="?", default="any")

    sub.add_parser("list", help="List enrolled fingers")

    p_del = sub.add_parser("delete", help="Delete enrolled finger(s)")
    p_del.add_argument("finger", nargs="?", default="all")

    args = parser.parse_args()
    tpl_dir = os.path.join(args.data_dir, "templates")

    if args.cmd == "list":
        from .matcher import TemplateStore
        store = TemplateStore(tpl_dir)
        fingers = store.list_fingers(args.user)
        print(f"Enrolled fingers for {args.user}: {fingers if fingers else '(none)'}")
        return

    if args.cmd == "delete":
        from .matcher import TemplateStore
        store = TemplateStore(tpl_dir)
        if args.finger == "all":
            n = store.delete_all_fingers(args.user)
            print(f"Deleted {n} finger(s) for {args.user}")
        else:
            ok = store.delete_finger(args.user, args.finger)
            print(f"Delete {args.finger}: {'OK' if ok else 'not found'}")
        return

    dev = make_device(args.data_dir)
    dev.open()
    try:
        if args.cmd == "calibrate":
            print("Keep finger OFF the sensor... calibrating background...")
            bg = dev.calibrate_background(3)
            save_png(os.path.join(args.data_dir, "bg_frame.png"), IMAGE_WIDTH, IMAGE_HEIGHT, bg)
            print("Done! Background calibrated.")

        elif args.cmd == "capture":
            print("Place your finger on the sensor...")
            img = dev.wait_for_finger(timeout=20.0)
            if img is None:
                sys.exit("Timed out waiting for finger.")
            save_png(args.output, IMAGE_WIDTH, IMAGE_HEIGHT, img)
            print(f"Captured and saved to {args.output}")

        elif args.cmd == "enroll":
            from .matcher import TemplateStore, extract_features
            store = TemplateStore(tpl_dir)
            samples = []
            print(f"Enrolling '{args.finger}' for user '{args.user}' ({args.stages} presses)...")
            i = 0
            while i < args.stages:
                print(f"  [{i+1}/{args.stages}] Place finger on sensor...", flush=True)
                img = dev.wait_for_finger(timeout=30.0)
                if img is None:
                    sys.exit("Timed out waiting for finger.")
                pts, desc = extract_features(img)
                if desc is None or len(pts) < 12:
                    print(f"    Low quality ({len(pts)} keypoints), lift and try again.")
                else:
                    samples.append(img)
                    i += 1
                    print(f"    Captured! ({len(pts)} keypoints)")
                if i < args.stages:
                    print("    Lift finger...", flush=True)
                    dev.wait_for_finger_lift(timeout=10.0)
            n = store.save_finger(args.user, args.finger, samples)
            print(f"Enrollment complete! Saved {n} templates for '{args.finger}'.")

        elif args.cmd == "verify":
            from .matcher import TemplateStore
            store = TemplateStore(tpl_dir)
            if not store.list_fingers(args.user):
                sys.exit(f"No fingers enrolled for {args.user}. Run 'enroll' first.")
            print("Place finger on sensor to verify...", flush=True)
            img = dev.wait_for_finger(timeout=20.0)
            if img is None:
                sys.exit("Timed out waiting for finger.")
            ok, fname, score = store.verify(args.user, img, args.finger)
            if ok:
                print(f"MATCH! finger='{fname}' (inliers={score})")
            else:
                print(f"NO MATCH (best='{fname}', inliers={score})")
                sys.exit(1)
    finally:
        dev.close()


if __name__ == "__main__":
    main()
