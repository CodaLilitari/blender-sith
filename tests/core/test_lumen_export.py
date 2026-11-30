# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for classic scalar 2.1 3DO export, walkable-face sorting, and KEY JOINTS 64 padding."""
from pathlib import Path
import tempfile
import unittest

from sith.audit.keylint import lintKeyHeader
from sith.key.key import Key, KeyFileFormat, KeyFlag, Keyframe, KeyframeFlag, KeyNode
from sith.key.keyExporter import kRetailPaddedJoints, padKeyFilesJoints64, padKeyJoints64
from sith.key.keyLoader import loadKey
from sith.key.keyWriter import saveKey
from sith.model.model3do import (FaceType, GeometryMode, LightMode, Mesh3do, Mesh3doFace,
                                 Mesh3doNode, Model3do, Model3doGeoSet, TextureMode)
from sith.model.model3doEdit import sortWalkableFacesFirst
from sith.model.model3doLoader import Model3doFileFormat, Model3doFileVersion, load3do
from sith.model.model3doWriter import save3do
from sith.types import Vector2f, Vector3f, Vector4f


def _make_platform_model():
    model = Model3do('platform.3do')
    model.materials = ['stone.mat']
    model.radius = 2.0
    model.insertOffset = Vector3f(0.0, 0.0, 0.0)
    mesh = Mesh3do(0, 'deck')
    mesh.radius = 2.0
    mesh.shadow = 1
    mesh.geometryMode = GeometryMode.Texture
    mesh.lightMode = LightMode.Gouraud
    mesh.textureMode = TextureMode.PerspectiveCorrected
    mesh.vertices = [
        Vector3f(0.0, 0.0, 0.0),
        Vector3f(1.0, 0.0, 0.0),
        Vector3f(1.0, 1.0, 0.0),
        Vector3f(0.0, 0.0, 1.0),
    ]
    mesh.vertexColors = [
        Vector4f(0.3, 0.6, 0.9, 1.0),
        Vector4f(0.5, 0.5, 0.5, 1.0),
        Vector4f(0.2, 0.2, 0.2, 1.0),
        Vector4f(0.8, 0.8, 0.8, 1.0),
    ]
    mesh.uvs = [Vector2f(0.0, 0.0), Vector2f(64.0, 0.0), Vector2f(64.0, 64.0)]
    mesh.normals = [Vector3f(0.0, 0.0, 1.0)] * 4

    def face(idxs, normal, color=(0.25, 0.25, 0.25, 1.0)):
        f = Mesh3doFace()
        f.materialIdx = 0
        f.type = FaceType.Normal
        f.geometryMode = GeometryMode.Texture
        f.lightMode = LightMode.Gouraud
        f.textureMode = TextureMode.PerspectiveCorrected
        f.color = Vector4f(*color)
        f.vertexIdxs = list(idxs)
        f.uvIdxs = [0, 1, 2]
        f.normal = Vector3f(*normal)
        return f

    # Wall, underside, walkable top #1, steep ramp (0.75 <= 0.8), walkable top #2
    mesh.faces = [
        face((0, 1, 3), (0.0, -1.0, 0.0)),
        face((0, 2, 1), (0.0, 0.0, -1.0)),
        face((0, 1, 2), (0.0, 0.0, 1.0)),
        face((1, 2, 3), (0.661438, 0.0, 0.75)),
        face((0, 3, 2), (0.0, 0.43589, 0.9)),
    ]
    geoset = Model3doGeoSet()
    geoset.meshes = [mesh]
    model.geosets = [geoset]
    node = Mesh3doNode('deck')
    node.idx = 0
    node.meshIdx = 0
    node.parentIdx = -1
    node.firstChildIdx = -1
    node.siblingIdx = -1
    node.numChildren = 0
    model.meshHierarchy = [node]
    return model


def _make_sample_key(name='walk.key', joints=18):
    k = Key(name)
    k.flags = KeyFlag.Loop
    k.numFrames = 10
    k.fps = 15.0
    k.numJoints = joints
    node = KeyNode()
    node.idx = 0
    node.meshName = 'k_torso'
    e0 = Keyframe()
    e0.frame = 0.0
    e0.flags = KeyframeFlag.OrientationChange
    e0.position = Vector3f(0.0, 0.0, 0.1)
    e0.orientation = Vector3f(0.0, 0.0, 0.0)
    e0.deltaRotation = Vector3f(0.0, 1.0, 0.0)
    e1 = Keyframe()
    e1.frame = 5.0
    e1.flags = KeyframeFlag.NoChange
    e1.position = Vector3f(0.0, 0.0, 0.1)
    e1.orientation = Vector3f(0.0, 5.0, 0.0)
    node.keyframes = [e0, e1]
    k.nodes = [node]
    return k


class ClassicScalarAndWalkableTests(unittest.TestCase):
    def test_strict_classic_21_writes_scalar_vertices_and_strips_shadow(self):
        model = _make_platform_model()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'platform.3do'
            # Even if caller passes Version2_3, classicScalar21 enforces classic scalar 3DO 2.1.
            save3do(model, path, Model3doFileVersion.Version2_3, 'test', classicScalar21=True)
            text = path.read_text(encoding='utf-8')
            self.assertIn('3DO 2.1', text)
            self.assertNotIn('SHADOW', text.upper())
            # Vertex rows must have exactly 5 whitespace-separated fields: "num: x y z i".
            in_verts = False
            vert_rows = []
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith('VERTICES '):
                    in_verts = True
                    continue
                if in_verts and stripped.startswith('TEXTURE VERTICES'):
                    break
                if in_verts and stripped and not stripped.startswith('#'):
                    vert_rows.append(stripped.split())
            self.assertEqual(len(vert_rows), 4)
            for row in vert_rows:
                self.assertEqual(len(row), 5, row)
            # Round-trip via strict loader preserves scalar intensity (average of 0.3, 0.6, 0.9 == 0.6).
            loaded, ver = load3do(path)
            self.assertEqual(ver, Model3doFileVersion.Version2_1)
            self.assertAlmostEqual(loaded.geosets[0].meshes[0].vertexColors[0].x, 0.6, places=6)

    def test_loader_accepts_red_21_rgba_vertex_rows_and_reexports_strict_scalar(self):
        red_21 = (
            'SECTION: HEADER\n3DO 2.1\n'
            'SECTION: MODELRESOURCE\nMATERIALS 1\n0: lc_ashlar.mat\n'
            'SECTION: GEOMETRYDEF\nRADIUS 1.0\nINSERT OFFSET 0 0 0\nGEOSETS 1\nGEOSET 0\nMESHES 1\n'
            'MESH 0\nNAME pil\nRADIUS 1.0\nGEOMETRYMODE 4\nLIGHTINGMODE 3\nTEXTUREMODE 1\n'
            'VERTICES 3\n'
            '0: 0.0 0.0 0.0 0.5 0.5 0.5 1\n'
            '1: 1.0 0.0 0.0 0.62 0.62 0.62 1\n'
            '2: 0.0 1.0 0.0 0.33 0.33 0.33 1\n'
            'TEXTURE VERTICES 3\n0: 0 0\n1: 16 0\n2: 0 16\n'
            'VERTEX NORMALS 3\n0: 0 0 1\n1: 0 0 1\n2: 0 0 1\n'
            'FACES 1\n0: 0 0x0 4 3 1 0 3 0, 0 1, 1 2, 2\n'
            'FACE NORMALS 1\n0: 0 0 1\n'
            'SECTION: HIERARCHYDEF\nHIERARCHY NODES 1\n'
            '0: 0x0 0x0 0 -1 -1 -1 0 0 0 0 0 0 0 0 0 0 pil\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'red_rgba21.3do'
            out = Path(tmp) / 'classic_scalar21.3do'
            src.write_text(red_21, encoding='utf-8')
            loaded, ver = load3do(src)
            self.assertEqual(ver, Model3doFileVersion.Version2_1)
            self.assertAlmostEqual(loaded.geosets[0].meshes[0].vertexColors[1].x, 0.62, places=6)
            save3do(loaded, out, Model3doFileVersion.Version2_1, 'strict', classicScalar21=True)
            reloaded, _ = load3do(out)
            self.assertAlmostEqual(reloaded.geosets[0].meshes[0].vertexColors[1].x, 0.62, places=6)

    def test_strict_classic_21_rejects_grim_and_colon_in_material_name(self):
        model = _make_platform_model()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.3do'
            with self.assertRaisesRegex(ValueError, 'text 3DO'):
                save3do(model, path, Model3doFileFormat.GrimFandango, 'test', classicScalar21=True)
            model.materials = ['bad:name.mat']
            with self.assertRaisesRegex(ValueError, ':'):
                save3do(model, path, Model3doFileVersion.Version2_1, 'test', classicScalar21=True)

    def test_sort_walkable_faces_first_edit_and_writer_option(self):
        model = _make_platform_model()
        original_z = [f.normal.z for f in model.geosets[0].meshes[0].faces]
        sorted_model, report = sortWalkableFacesFirst(model)
        # Original model is untouched.
        self.assertEqual([f.normal.z for f in model.geosets[0].meshes[0].faces], original_z)
        self.assertEqual(report['total_faces'], 5)
        self.assertEqual(report['walkable_faces'], 2)
        self.assertEqual(report['meshes_reordered'], 1)
        # Stable order: walkable (1.0, 0.9) first, then wall (0.0), underside (-1.0), steep ramp (0.75).
        self.assertEqual([round(f.normal.z, 2) for f in sorted_model.geosets[0].meshes[0].faces],
                         [1.0, 0.9, 0.0, -1.0, 0.75])
        self.assertEqual(report['meshes'][0]['face_map'], [2, 3, 0, 4, 1])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sorted.3do'
            save3do(model, path, Model3doFileVersion.Version2_1, 'test',
                    classicScalar21=True, sortWalkableFacesFirst=True)
            loaded, _ = load3do(path)
            self.assertEqual([round(f.normal.z, 2) for f in loaded.geosets[0].meshes[0].faces],
                             [1.0, 0.9, 0.0, -1.0, 0.75])
        # Original still untouched after writer sort.
        self.assertEqual([f.normal.z for f in model.geosets[0].meshes[0].faces], original_z)


class PadJoints64Tests(unittest.TestCase):
    def test_save_key_pad_joints_64_keeps_tracks_and_clears_lint_recommendation(self):
        k = _make_sample_key('kyrun.key', joints=18)
        self.assertEqual([r['code'] for r in lintKeyHeader(k)['recommendations']], ['joints_64'])
        padded = padKeyJoints64(k)
        self.assertEqual(k.numJoints, 18)
        self.assertEqual(padded.numJoints, kRetailPaddedJoints)
        self.assertEqual(len(padded.nodes), 1)
        self.assertEqual(lintKeyHeader(padded)['recommendations'], [])

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'kyrun.key'
            saveKey(k, out, 'test', padJoints64=True)
            self.assertEqual(k.numJoints, 18)
            loaded = loadKey(out)
            self.assertEqual(loaded.numJoints, 64)
            self.assertEqual(len(loaded.nodes), 1)
            self.assertEqual(loaded.nodes[0].meshName, 'k_torso')
            self.assertEqual(len(loaded.nodes[0].keyframes), 2)
            self.assertEqual(lintKeyHeader(loaded)['recommendations'], [])

    def test_pad_joints_64_rejects_above_64_and_binary(self):
        too_many = _make_sample_key(joints=65)
        with self.assertRaisesRegex(ValueError, '64'):
            padKeyJoints64(too_many)
        binary = _make_sample_key(joints=18)
        binary.fileFormat = KeyFileFormat.GrimBinary
        with self.assertRaisesRegex(ValueError, 'text KEY'):
            padKeyJoints64(binary)

    def test_batch_pad_key_files_joints_64(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src'
            out = Path(tmp) / 'out'
            src.mkdir()
            p18 = src / 'a.key'
            p64 = src / 'b.key'
            saveKey(_make_sample_key('a.key', joints=18), p18, 'a')
            saveKey(_make_sample_key('b.key', joints=64), p64, 'b')
            report = padKeyFilesJoints64([p18, p64], out)
            self.assertEqual(report['status'], 'padded')
            self.assertEqual(report['padded_count'], 1)
            self.assertEqual(report['unchanged_count'], 1)
            self.assertEqual(report['unchanged'], ['b.key'])
            self.assertTrue((out / 'a.key').is_file())
            self.assertFalse((out / 'b.key').exists())
            reloaded = loadKey(out / 'a.key')
            self.assertEqual(reloaded.numJoints, 64)
            self.assertEqual(len(reloaded.nodes), 1)
            # Refuses overwrite by default.
            with self.assertRaisesRegex(ValueError, 'already exists'):
                padKeyFilesJoints64([p18], out)
            # Allows overwrite when explicitly enabled.
            report2 = padKeyFilesJoints64([p18], out, overwrite=True)
            self.assertEqual(report2['padded_count'], 1)


if __name__ == '__main__':
    unittest.main()
