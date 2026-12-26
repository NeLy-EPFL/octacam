"""Display transforms (rotation + flips) baked into recorded video.

The GUI shows each camera through the CSS transform `scale(sx, sy)
rotate(deg)` (`web/static/js/grid.js`). CSS composes right-to-left, so a
video reproduces it by rotating first (clockwise for a positive angle), then
flipping along the screen axes. Only what the View tab produces is supported:
90 deg steps, and flips (a negative scale; its magnitude is ignored).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from octacam.config import CameraConfig

log = logging.getLogger("octacam")


@dataclass(frozen=True)
class DisplayTransform:
    """A bakeable display orientation: a clockwise 0/90/180/270 deg rotation, then
    flips along the screen axes.
    """

    rotation_deg: int = 0
    flip_h: bool = False
    flip_v: bool = False

    @property
    def is_identity(self) -> bool:
        return self.rotation_deg == 0 and not self.flip_h and not self.flip_v

    def output_size(self, width: int, height: int) -> tuple[int, int]:
        """The (width, height) after this transform (90 deg/270 deg swap the axes)."""
        if self.rotation_deg in (90, 270):
            return (height, width)
        return (width, height)

    def to_dict(self) -> dict:
        return {
            "rotation_deg": self.rotation_deg,
            "flip_h": self.flip_h,
            "flip_v": self.flip_v,
        }

    @classmethod
    def from_dict(cls, data: dict) -> DisplayTransform:
        return cls(
            rotation_deg=_normalize_rotation(data.get("rotation_deg", 0)),
            flip_h=bool(data.get("flip_h", False)),
            flip_v=bool(data.get("flip_v", False)),
        )

    @classmethod
    def from_scale_rotation(
        cls, scale_x: float, scale_y: float, rotation_deg: float
    ) -> DisplayTransform:
        """Build from the GUI's display vocabulary (negative scale = flip)."""
        return cls(
            rotation_deg=_normalize_rotation(rotation_deg),
            flip_h=scale_x < 0,
            flip_v=scale_y < 0,
        )


def _normalize_rotation(rotation_deg: float) -> int:
    """Snap a rotation to 0/90/180/270; non-multiples of 90 fall back to 0."""
    deg = round(float(rotation_deg)) % 360
    if deg % 90 != 0:
        log.warning(
            "Display rotation %s\N{DEGREE SIGN} is not a multiple of 90; ignoring it "
            "(only 90\N{DEGREE SIGN} steps can be baked into a video)",
            rotation_deg,
        )
        return 0
    return deg


def from_camera_config(cfg: CameraConfig) -> DisplayTransform:
    """The bakeable transform of a camera's configured display."""
    return DisplayTransform.from_scale_rotation(
        cfg.scale_x, cfg.scale_y, cfg.rotation_deg
    )


def apply_display_transform(array: np.ndarray, t: DisplayTransform) -> np.ndarray:
    """`array` rotated then flipped per `t`, C-contiguous (the writer casts it
    to raw bytes).

    It runs in each camera's grab loop for every recorded frame, so it uses
    OpenCV's SIMD kernels: numpy's strided copy took 8-14 ms for a quarter turn
    of a 2048x2048 frame, longer than a 125 fps frame period (OpenCV: 0.7 ms).
    """
    if t.is_identity:
        return array
    import cv2

    rotation, flip = t.rotation_deg, t.flip_h
    if t.flip_v:
        # A vertical flip is a horizontal one of the frame turned half a turn
        # more, so both flips together are that half turn alone.
        rotation, flip = (rotation + 180) % 360, not flip
    if not flip:
        clockwise = {
            0: None,
            90: cv2.ROTATE_90_CLOCKWISE,
            180: cv2.ROTATE_180,
            270: cv2.ROTATE_90_COUNTERCLOCKWISE,
        }[rotation]
        return array if clockwise is None else cv2.rotate(array, clockwise)
    # Turned, then mirrored left-right.
    if rotation == 0:
        return cv2.flip(array, 1)
    if rotation == 180:
        return cv2.flip(array, 0)
    transposed = cv2.transpose(array)
    if rotation == 270:
        # In place: a second fresh frame-sized buffer costs more than the flip.
        cv2.flip(transposed, -1, dst=transposed)
    return transposed
