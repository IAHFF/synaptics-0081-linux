"""
Fingerprint image preprocessing, template storage, and geometric matching
for 112x112 capacitive touch sensors (Synaptics 06cb:0081).

Uses OpenCV CLAHE enhancement + SIFT/AKAZE local descriptors + Lowe ratio test
+ rigid/partial-affine RANSAC geometric verification.
"""
import json
import logging
import math
import os
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from .device import IMAGE_HEIGHT, IMAGE_WIDTH

log = logging.getLogger("synaptics_0081.matcher")

# Thresholds tuned for 112x112 capacitive ridge images (upscaled 2x to 224x224)
MIN_INLIERS_MATCH = 10
RATIO_TEST = 0.78
SCALE_TOLERANCE = 0.20  # Reject non-rigid warps outside [0.80, 1.20]


def preprocess_image(raw_112x112: bytes) -> np.ndarray:
    """Enhance ridge/valley contrast and upscale 2x for stable keypoint detection."""
    img = np.frombuffer(raw_112x112, dtype=np.uint8).reshape((IMAGE_HEIGHT, IMAGE_WIDTH))
    # Gentle denoise + CLAHE for local ridge contrast
    blur = cv2.GaussianBlur(img, (3, 3), 0.6)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    enh = clahe.apply(blur)
    # Upscale 2x with bicubic interpolation so ridges are ~8-12px wide for SIFT
    up = cv2.resize(enh, (IMAGE_WIDTH * 2, IMAGE_HEIGHT * 2), interpolation=cv2.INTER_CUBIC)
    return up


def _create_detector():
    # SIFT is patent-free and built into OpenCV >= 4.4; gives float32 descriptors
    # with excellent repeatability on fingerprint ridge endings/bifurcations.
    return cv2.SIFT_create(nfeatures=400, contrastThreshold=0.02, edgeThreshold=15)


def extract_features(raw_112x112: bytes) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """Return (keypoints_xy [N,2] float32, descriptors [N,128] float32)."""
    img = preprocess_image(raw_112x112)
    det = _create_detector()
    kps, desc = det.detectAndCompute(img, None)
    if not kps or desc is None or len(kps) < 6:
        return np.zeros((0, 2), dtype=np.float32), None
    pts = np.array([kp.pt for kp in kps], dtype=np.float32)
    return pts, desc.astype(np.float32)


def match_pair(
    pts1: np.ndarray,
    desc1: Optional[np.ndarray],
    pts2: np.ndarray,
    desc2: Optional[np.ndarray],
) -> int:
    """
    Match two fingerprint feature sets with Lowe's ratio test + partial-affine
    RANSAC geometric verification. Returns count of geometrically consistent inliers.
    """
    if desc1 is None or desc2 is None or len(desc1) < 6 or len(desc2) < 6:
        return 0

    bf = cv2.BFMatcher(cv2.NORM_L2)
    knn = bf.knnMatch(desc1, desc2, k=2)

    good = []
    for pair in knn:
        if len(pair) == 2:
            m, n = pair
            if m.distance < RATIO_TEST * n.distance:
                good.append(m)

    if len(good) < 4:
        return 0

    src = np.float32([pts1[m.queryIdx] for m in good]).reshape(-1, 1, 2)
    dst = np.float32([pts2[m.trainIdx] for m in good]).reshape(-1, 1, 2)

    M, inliers = cv2.estimateAffinePartial2D(
        src,
        dst,
        method=cv2.RANSAC,
        ransacReprojThreshold=4.5,
        maxIters=2000,
        confidence=0.99,
    )
    if M is None or inliers is None:
        return 0

    # Verify the recovered transform is nearly rigid (scale close to 1.0)
    scale = math.hypot(M[0, 0], M[0, 1])
    if abs(scale - 1.0) > SCALE_TOLERANCE:
        return 0

    return int(inliers.sum())


class TemplateStore:
    """Manages enrolled fingerprint templates on disk (per user, per finger)."""

    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        os.makedirs(self.base_dir, exist_ok=True)

    def _user_dir(self, username: str) -> str:
        safe = "".join(c for c in username if c.isalnum() or c in ("-", "_", "."))
        return os.path.join(self.base_dir, safe)

    def _finger_path(self, username: str, finger_name: str) -> str:
        safe_f = "".join(c for c in finger_name if c.isalnum() or c in ("-", "_"))
        return os.path.join(self._user_dir(username), f"{safe_f}.npz")

    def list_fingers(self, username: str) -> List[str]:
        udir = self._user_dir(username)
        if not os.path.isdir(udir):
            return []
        out = []
        for fn in sorted(os.listdir(udir)):
            if fn.endswith(".npz"):
                out.append(fn[:-4])
        return out

    def save_finger(self, username: str, finger_name: str, samples: List[bytes]) -> int:
        """Extract features for all enrolled impressions and save to .npz."""
        udir = self._user_dir(username)
        os.makedirs(udir, exist_ok=True)
        arrays: Dict[str, np.ndarray] = {}
        valid = 0
        for raw in samples:
            pts, desc = extract_features(raw)
            if desc is not None and len(pts) >= 6:
                arrays[f"pts_{valid}"] = pts
                arrays[f"desc_{valid}"] = desc
                valid += 1
        if valid == 0:
            raise ValueError("No usable fingerprint features extracted")
        arrays["count"] = np.array([valid], dtype=np.int32)
        np.savez_compressed(self._finger_path(username, finger_name), **arrays)
        return valid

    def delete_finger(self, username: str, finger_name: str) -> bool:
        path = self._finger_path(username, finger_name)
        if os.path.isfile(path):
            os.remove(path)
            return True
        return False

    def delete_all_fingers(self, username: str) -> int:
        removed = 0
        for f in self.list_fingers(username):
            if self.delete_finger(username, f):
                removed += 1
        return removed

    def verify(
        self,
        username: str,
        raw_112x112: bytes,
        finger_name: str = "any",
        min_inliers: int = MIN_INLIERS_MATCH,
    ) -> Tuple[bool, Optional[str], int]:
        """
        Verify a captured 112x112 image against enrolled templates.
        Returns (matched, best_finger_name, best_inlier_score).
        """
        q_pts, q_desc = extract_features(raw_112x112)
        if q_desc is None:
            return False, None, 0

        candidates = (
            self.list_fingers(username)
            if finger_name in ("any", "", None)
            else ([finger_name] if finger_name in self.list_fingers(username) else [])
        )

        best_score = 0
        best_finger: Optional[str] = None
        for fname in candidates:
            path = self._finger_path(username, fname)
            if not os.path.isfile(path):
                continue
            data = np.load(path)
            count = int(data["count"][0])
            for i in range(count):
                score = match_pair(q_pts, q_desc, data[f"pts_{i}"], data[f"desc_{i}"])
                if score > best_score:
                    best_score = score
                    best_finger = fname
                    if best_score >= min_inliers * 2:
                        return True, best_finger, best_score

        return best_score >= min_inliers, best_finger, best_score
