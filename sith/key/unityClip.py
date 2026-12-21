# SPDX-License-Identifier: GPL-3.0-or-later
"""Read Unity's compressed (Mecanim) generic animation clips without Unity or Blender.

A non-legacy ``AnimationClip`` keeps its curves in ``m_MuscleClip.m_Clip``, split three ways, and
``m_ClipBindingConstant`` names what each curve drives:

- **Streamed** (``m_StreamedClip``: ``data`` as 32-bit words, ``curveCount``): a stream of frames,
  each a float32 time, an int32 key count, then per key an int32 curve number and four float32
  coefficients. A key starts a cubic segment of its curve,
  ``value(t) = ((c0 * dt + c1) * dt + c2) * dt + c3`` with ``dt`` the time since the frame, until
  that curve's next key. The first frame sits at ``-FLT_MAX`` and the last at ``+inf``.
- **Dense** (``m_DenseClip``): ``m_FrameCount`` rows of ``m_CurveCount`` samples, ``m_SampleRate``
  rows a second from ``m_BeginTime``, linear between rows.
- **Constant** (``m_ConstantClip``): one value per curve.

Curve numbers run streamed first, then dense, then constant. Each generic binding takes curves in
order: on a Transform (``typeID`` 4) a position (``attribute`` 1), scale (3) or Euler rotation (4)
takes three and a rotation (2) four (quaternion x, y, z, w); anything else takes one. A binding's
``path`` is the CRC-32 of the bound transform's path, names joined by ``/``, below the object the
clips bind from (``pathHash``). That object is not always the Animator's own: Star Wars: Galaxy of
Heroes characters bind below the Animator's ``Scaler`` child.

This is the layout AssetStudio's ``AnimationClipConverter`` reads; the module is an independent
reading of it. On SWGOH's ``char_droideka_pre`` (Unity 6000.3, eight clips, Red, 2026-11-30):

- every clip's binding curve count equals its streamed + dense + constant count;
- streamed segments meet the next key's value within 1.3e-7;
- 40 to 42 of each clip's 41 to 45 constant positions equal the transforms' rest positions;
- the idle and roll cycles close.

Quaternions come out within 0.001 of unit length at the clip's own sample times. For dense rotations
sampleTransformChannels aligns equivalent signs before normalised linear interpolation.

Loading the clip objects (UnityPy or similar) is left to the caller: the functions here take plain
numbers.
"""
import struct
import zlib
from typing import Dict, Iterable, List, Sequence, Tuple

import numpy as np

__all__ = ['kTransformTypeId', 'curveCount', 'pathHash', 'streamedFrames', 'ClipCurves', 'bindingLayout',
           'sampleTransformChannels']

kTransformTypeId = 4
_kTransformCurves = {1: 3, 2: 4, 3: 3, 4: 3}
_kChannel = {1: 'position', 2: 'rotation', 3: 'scale', 4: 'euler'}


def curveCount(typeId: int, attribute: int) -> int:
    """Curves one generic binding takes."""
    return _kTransformCurves.get(attribute, 1) if typeId == kTransformTypeId else 1


def pathHash(path: str) -> int:
    """The binding hash of a transform path (``'a/b/c'``; the binding object itself is ``''``)."""
    return zlib.crc32(path.encode('utf-8'))


def streamedFrames(words: Sequence[int]) -> List[Tuple[float, List[Tuple[int, Tuple[float, float, float, float]]]]]:
    """Frames of a streamed clip: ``[(time, [(curve, (c0, c1, c2, c3)), ...]), ...]``."""
    raw = struct.pack(f'<{len(words)}I', *[int(w) & 0xFFFFFFFF for w in words])
    frames, offset = [], 0
    while offset < len(raw):
        time, count = struct.unpack_from('<fi', raw, offset)
        offset += 8
        keys = []
        for _ in range(count):
            curve, c0, c1, c2, c3 = struct.unpack_from('<i4f', raw, offset)
            offset += 20
            keys.append((curve, (c0, c1, c2, c3)))
        frames.append((time, keys))
    return frames


class ClipCurves:
    """Every curve of one clip, evaluated by curve number."""

    def __init__(self, streamedWords: Sequence[int] = (), streamedCount: int = 0, denseSamples: Sequence[float] = (),
                 denseCurveCount: int = 0, denseRate: float = 30.0, denseBegin: float = 0.0,
                 constants: Sequence[float] = ()):
        self.frames = streamedFrames(streamedWords)
        self.streamedCount = int(streamedCount)
        self.denseCount = int(denseCurveCount)
        samples = np.asarray(denseSamples, float)
        self.dense = samples.reshape(-1, self.denseCount) if self.denseCount else np.zeros((0, 0))
        self.denseRate, self.denseBegin = float(denseRate), float(denseBegin)
        self.constants = np.asarray(constants, float)
        self.segments: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
        gathered: Dict[int, list] = {}
        for time, keys in self.frames:
            for curve, coefficients in keys:
                gathered.setdefault(curve, []).append((time, coefficients))
        for curve, rows in gathered.items():
            self.segments[curve] = (np.array([r[0] for r in rows], float), np.array([r[1] for r in rows], float))

    @property
    def total(self) -> int:
        return self.streamedCount + self.denseCount + len(self.constants)

    def _denseIndices(self, times):
        rows = len(self.dense)
        if not rows:
            raise ValueError('Dense clip has no sample rows')
        position = np.clip((np.asarray(times, float) - self.denseBegin) * self.denseRate, 0, rows - 1)
        lower = np.floor(position).astype(int)
        return lower, np.minimum(lower + 1, rows - 1), position - lower

    def _denseRotation(self, start, times, path):
        """Interpolate four consecutive dense curves together in the same quaternion hemisphere."""
        lower, upper, weight = self._denseIndices(times)
        rows = _unitQuaternions(self.dense[:, start:start + 4], path)
        # Consecutive negative dots require a sign change. Accumulate over authored
        # rows so any subset or ordering of requested times gives the same signs.
        dots = np.sum(rows[:-1] * rows[1:], axis=1)
        rows[1:] *= np.cumprod(np.where(dots < 0, -1., 1.))[:, None]
        return rows[lower] * (1 - weight[..., None]) + rows[upper] * weight[..., None]

    def evaluate(self, curve: int, times) -> np.ndarray:
        """Values of curve ``curve`` at ``times`` (seconds)."""
        times = np.asarray(times, float)
        if curve < self.streamedCount:
            if curve not in self.segments:
                raise ValueError(f'Streamed curve {curve} has no keys')
            starts, coefficients = self.segments[curve]
            k = np.clip(np.searchsorted(starts, times, side='right') - 1, 0, len(starts) - 1)
            dt = np.where(np.isfinite(starts[k]) & (np.abs(starts[k]) < 1e30), times - starts[k], 0.0)
            c = coefficients[k]
            return ((c[..., 0] * dt + c[..., 1]) * dt + c[..., 2]) * dt + c[..., 3]
        curve -= self.streamedCount
        if curve < self.denseCount:
            lower, upper, weight = self._denseIndices(times)
            return self.dense[lower, curve] * (1 - weight) + self.dense[upper, curve] * weight
        return np.full(times.shape, self.constants[curve - self.denseCount])


def bindingLayout(bindings: Iterable[Tuple[int, int, int]]) -> Tuple[List[Tuple[int, int, int, int]], int]:
    """``bindings`` as ``(path hash, attribute, typeID)`` -> ``[(path hash, attribute, first curve, curves)]`` and the
    total curve count."""
    layout, first = [], 0
    for path, attribute, typeId in bindings:
        count = curveCount(typeId, attribute)
        layout.append((int(path), int(attribute) if typeId == kTransformTypeId else -1, first, count))
        first += count
    return layout, first


def _unitQuaternions(values, path):
    length = np.linalg.norm(values, axis=-1, keepdims=True)
    if not np.isfinite(length).all() or (length <= 1e-12).any():
        raise ValueError(f'Invalid quaternion on {path!r}: nonfinite or near-zero length')
    return values / length


def sampleTransformChannels(curves: ClipCurves, bindings, paths: Dict[int, str], times) -> Dict[str, Dict[str, np.ndarray]]:
    """Transform channels at ``times``: ``{path: {'position'|'rotation'|'scale'|'euler': (T, n)}}``. ``paths`` maps
    binding hashes to transform paths; bindings it does not know are skipped. Rotations are normalised.
    A near-zero or nonfinite quaternion raises ValueError with its transform path."""
    layout, total = bindingLayout(bindings)
    if total != curves.total:
        raise ValueError(f'Bindings take {total} curves; the clip has {curves.total}')
    out: Dict[str, Dict[str, np.ndarray]] = {}
    for path, attribute, first, count in layout:
        if attribute not in _kChannel or path not in paths:
            continue
        start = first - curves.streamedCount
        if attribute == 2 and 0 <= start and start + count <= curves.denseCount:
            values = curves._denseRotation(start, times, paths[path])
        else:
            values = np.stack([curves.evaluate(first + k, times) for k in range(count)], axis=-1)
        if attribute == 2:
            values = _unitQuaternions(values, paths[path])
        out.setdefault(paths[path], {})[_kChannel[attribute]] = values
    return out
