# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicit standalone PNG input via Blender's image decoder in a fresh process."""
import struct


def loadPng(path, *, mask=False):
    with open(path, "rb") as stream:
        h = stream.read(33)
    if len(h) != 33 or not h.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"):
        raise ValueError("Expected PNG input")
    w, height, bits, kind = struct.unpack_from(">IIBB", h, 16)
    if not (1 <= w <= 4096 and 1 <= height <= 4096 and bits == 8 and kind in (2, 6)):
        raise ValueError("Use an 8-bit RGB or RGBA PNG, up to 4096 per side")
    if mask and kind != 6:
        raise ValueError("Projection requires an RGBA PNG with a feature mask in alpha")

    import bpy
    import numpy as np
    if not bpy.app.background:
        raise RuntimeError("Use a background Blender process for the image job")
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        image.colorspace_settings.name = "Non-Color"
        image.alpha_mode = "STRAIGHT"
        if tuple(image.size) != (w, height) or len(image.pixels) != w * height * 4:
            raise ValueError("Unexpected PNG dimensions or channels")
        pixels = np.empty(w * height * 4, np.float32)
        image.pixels.foreach_get(pixels)
        result = pixels.reshape(height, w, 4)[::-1]
        if mask and result[:, :, 3].min() >= 1.:
            raise ValueError("Mask the projected feature using PNG transparency")
        if not mask and result[:, :, 3].min() < 1.:
            raise ValueError("RGB565 requires an opaque page")
        return result
    finally:
        bpy.data.images.remove(image)
