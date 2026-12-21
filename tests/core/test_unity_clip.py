# SPDX-License-Identifier: GPL-3.0-or-later
"""Unity Mecanim clip decoding on synthetic clips (no Unity, no game data)."""
import math
import struct
import unittest
import zlib

import numpy as np

from sith.key.unityClip import ClipCurves, bindingLayout, curveCount, pathHash, sampleTransformChannels, streamedFrames


def words(frames):
    """[(time, [(curve, (c0, c1, c2, c3))])] -> 32-bit words, as m_StreamedClip.data holds them."""
    raw = b''
    for time, keys in frames:
        raw += struct.pack('<fi', time, len(keys))
        for curve, c in keys:
            raw += struct.pack('<i4f', curve, *c)
    return list(struct.unpack(f'<{len(raw) // 4}I', raw))


FLT_MAX = 3.4028234663852886e38


class StreamedTests(unittest.TestCase):
    def setUp(self):
        # curve 0: a cubic from t = 0 and another from t = 0.5; curve 1: constant 2.0 throughout
        self.frames = [(-FLT_MAX, [(0, (0, 0, 0, 1.0)), (1, (0, 0, 0, 2.0))]),
                       (0.0, [(0, (0.5, -1.0, 2.0, 1.0))]),
                       (0.5, [(0, (0.0, 0.0, -1.0, 1.0 + 0.5 * 2.0 - 0.25 * 1.0 + 0.125 * 0.5))]),
                       (math.inf, [])]
        self.curves = ClipCurves(words(self.frames), streamedCount=2)

    def test_frames_round_trip(self):
        back = streamedFrames(words(self.frames))
        self.assertEqual(len(back), 4)
        self.assertEqual([k[0] for k in back[1][1]], [0])
        self.assertAlmostEqual(back[2][0], 0.5)

    def test_cubic_segments(self):
        t = np.array([0.0, 0.1, 0.3, 0.49])
        expected = ((0.5 * t - 1.0) * t + 2.0) * t + 1.0
        np.testing.assert_allclose(self.curves.evaluate(0, t), expected, rtol=1e-6)
        t2 = np.array([0.5, 0.7, 1.0])
        start = 1.0 + 0.5 * 2.0 - 0.25 * 1.0 + 0.125 * 0.5
        np.testing.assert_allclose(self.curves.evaluate(0, t2), start - (t2 - 0.5), rtol=1e-6)

    def test_segments_meet(self):
        # the first segment at t = 0.5 equals the second's start value
        self.assertAlmostEqual(float(self.curves.evaluate(0, [0.4999999])[0]), float(self.curves.evaluate(0, [0.5])[0]), places=5)

    def test_prefix_frame_is_constant(self):
        np.testing.assert_allclose(self.curves.evaluate(1, [-1.0, 0.0, 3.0]), 2.0)


class DenseConstantLayoutTests(unittest.TestCase):
    def test_dense_is_linear_between_rows_and_constant_follows(self):
        dense = np.array([[0.0, 10.0], [1.0, 20.0], [3.0, 40.0]])          # 3 rows, 2 curves, 2 rows a second
        c = ClipCurves(denseSamples=dense.ravel(), denseCurveCount=2, denseRate=2.0, denseBegin=0.0, constants=[7.0])
        np.testing.assert_allclose(c.evaluate(0, [0.0, 0.25, 0.5, 0.75, 1.0]), [0.0, 0.5, 1.0, 2.0, 3.0])
        np.testing.assert_allclose(c.evaluate(1, [0.25]), [15.0])
        np.testing.assert_allclose(c.evaluate(2, [0.0, 9.0]), [7.0, 7.0])
        self.assertEqual(c.total, 3)

    def test_opposite_dense_signs_are_aligned_before_sampling(self):
        rows = np.array([[0., 0., 0., 1.], [0., 0., 0., -1.], [0., 0., 0., 1.]])
        before = rows.copy()
        c = ClipCurves(denseSamples=rows, denseCurveCount=4, denseRate=1.0)
        # Sample out of order so sign alignment cannot rely on requested times.
        out = sampleTransformChannels(c, [(7, 2, 4)], {7: 'arm'}, [1.5, 0.5, 1.0, 0.0, 2.0])
        np.testing.assert_allclose(out['arm']['rotation'], [[0, 0, 0, 1]] * 5)
        np.testing.assert_array_equal(rows, before)

    def test_dense_rotation_uses_short_arc_and_correct_curve_offset(self):
        # One streamed float, three dense translation curves, a dense rotation,
        # and a constant scale. The second quaternion encodes a positive 90° turn.
        root = 17
        q = math.sqrt(0.5)
        rows = [[0, 2, 4, 0, 0, 0, 1], [2, 4, 6, 0, 0, -q, -q]]
        c = ClipCurves(streamedCount=1, denseSamples=rows, denseCurveCount=7, denseRate=2.0,
                       denseBegin=3.0, constants=[1, 1, 1])
        bindings = [(8, 7, 114), (root, 1, 4), (root, 2, 4), (root, 3, 4)]
        result = sampleTransformChannels(c, bindings, {root: 'head'}, [0., 3.25, 4.])['head']
        np.testing.assert_allclose(result['rotation'], [[0, 0, 0, 1],
                                                        [0, 0, math.sin(math.pi / 8), math.cos(math.pi / 8)],
                                                        [0, 0, q, q]])
        np.testing.assert_allclose(result['position'][1], [1, 3, 5])

    def test_invalid_rotation_does_not_emit_nonfinite_values(self):
        for component in (0.0, 1e-20, math.inf, math.nan):
            bad = [0., 0., 0., component]
            for c in (ClipCurves(constants=bad), ClipCurves(denseSamples=bad, denseCurveCount=4)):
                with self.assertRaisesRegex(ValueError, 'quaternion'):
                    sampleTransformChannels(c, [(7, 2, 4)], {7: 'arm'}, [0.0])

    def test_layout_counts_curves_per_binding(self):
        self.assertEqual([curveCount(4, a) for a in (1, 2, 3, 4)], [3, 4, 3, 3])
        self.assertEqual(curveCount(114, 1), 1)
        layout, total = bindingLayout([(11, 1, 4), (11, 2, 4), (12, 3, 4), (13, 7, 114)])
        self.assertEqual([(f, n) for _, _, f, n in layout], [(0, 3), (3, 4), (7, 3), (10, 1)])
        self.assertEqual(total, 11)

    def test_path_hash_is_crc32(self):
        self.assertEqual(pathHash('pelvicJNT/spine1JNT'), zlib.crc32(b'pelvicJNT/spine1JNT'))
        self.assertEqual(pathHash(''), 0)

    def test_sample_transform_channels(self):
        a, b = pathHash('root/a'), pathHash('root/b')
        consts = [1, 2, 3, 0, 0, 0.6, 0.8, 5]                              # a: position, rotation; b: one float curve
        c = ClipCurves(constants=consts)
        out = sampleTransformChannels(c, [(a, 1, 4), (a, 2, 4), (b, 9, 114)], {a: 'root/a', b: 'root/b'}, [0.0, 0.1])
        np.testing.assert_allclose(out['root/a']['position'], [[1, 2, 3]] * 2)
        np.testing.assert_allclose(out['root/a']['rotation'], [[0, 0, 0.6, 0.8]] * 2)
        self.assertNotIn('root/b', out)
        with self.assertRaises(ValueError):
            sampleTransformChannels(c, [(a, 1, 4)], {a: 'root/a'}, [0.0])


if __name__ == '__main__':
    unittest.main()
