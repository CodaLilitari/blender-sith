# SPDX-License-Identifier: GPL-3.0-or-later
"""The Sith Audits panel in real Blender: retail limits, piece colours, file audits and KEY reseating."""
import hashlib
import json
from pathlib import Path
import struct
import tempfile
from types import MethodType, SimpleNamespace
from unittest import mock

import bpy

from app.support import SceneTestCase
from sith import app
from sith.audit.budget import auditBudget
from sith.audit.segmentation import pieceColours
from sith.key import keyReseat
from sith.key.key import Key, Keyframe, KeyframeFlag, KeyNode
from sith.key.keyWriter import saveKey
from sith.model import model3doWriter
from sith.model.model3do import Mesh3doNodeType
from sith.model.model3doExporter import export3do, makeModel3doFromObj
from sith.model.model3doLoader import Model3doFileVersion, load3do
from sith.model.utils import kModel3doGeometryMode
from sith.types import Vector3f

R, D, H, O = 0.01, 0.012, 0.02, 0.001   # two boxes that overlap by 2 * O at their seat (JK units)


def box(lo, hi):
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    vertices = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
                (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    return vertices, [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]


def entry(frame, position=(0.0, 0.0, 0.0)):
    k = Keyframe()
    k.frame = frame
    k.flags = KeyframeFlag.NoChange
    k.position = Vector3f(*position)
    k.orientation = Vector3f(0.0, 0.0, 0.0)
    k.deltaPosition = Vector3f(0.0, 0.0, 0.0)
    k.deltaRotation = Vector3f(0.0, 0.0, 0.0)
    return k


def key(name, tracks, joints=2, frames=10):
    k = Key(name)
    k.numJoints, k.numFrames, k.fps, k.nodeTypes = joints, frames, 15.0, Mesh3doNodeType.Nothing
    for index, entries in tracks:
        node = KeyNode()
        node.idx, node.meshName, node.keyframes = index, f'n{index}', entries
        k.nodes.append(node)
    return k


# Kyle's layout, which Reseat KEYs needs: (name, parent, rest position). The hip and the torso's
# carrier hang from the root, the torso from the carrier, the thighs from the hip.
KYLE = (('$$$dummy', -1, (0.0, 0.0, 0.0)), ('$$$dummy', 0, (0.0, 0.0, 0.01)), ('k_hip', 0, (0.0, 0.0, -0.01)),
        ('k_torso', 1, (0.0, 0.0, 0.006)), ('k_lthigh', 2, (-0.008, 0.0, -0.001)),
        ('k_rthigh', 2, (0.008, 0.0, -0.001)), ('k_lshouldr', 3, (-0.02, 0.0, 0.036)),
        ('k_lforearm', 6, (-0.011, 0.0, -0.033)), ('k_lhand', 7, (-0.002, 0.0, -0.028)),
        ('k_rshouldr', 3, (0.02, 0.0, 0.036)), ('k_rforearm', 9, (0.011, 0.0, -0.033)),
        ('k_rhand', 10, (0.002, 0.0, -0.028)), ('k_neck', 3, (0.0, 0.0, 0.044)), ('k_head', 12, (0.0, 0.0, 0.006)))
HIP, THIGHS = 2, (4, 5)


def kyle_3do(hip='k_hip'):
    """Kyle's layout as hand-written 3DO 2.1 text; the root carries one box."""
    vertices, faces = box((-R, -D, -H), (R, D, O))
    lines = ['SECTION: HEADER', '3DO 2.1', 'SECTION: MODELRESOURCE', 'MATERIALS 0', 'SECTION: GEOMETRYDEF',
             'RADIUS 1', 'INSERT OFFSET 0 0 0', 'GEOSETS 1', 'GEOSET 0', 'MESHES 1', 'MESH 0', 'NAME box', 'RADIUS 1',
             'GEOMETRYMODE 4', 'LIGHTINGMODE 3', 'TEXTUREMODE 3', f'VERTICES {len(vertices)}',
             *(f'{i}: {x!r} {y!r} {z!r} 0' for i, (x, y, z) in enumerate(vertices)),
             'TEXTURE VERTICES 1', '0: 0 0', 'VERTEX NORMALS', *(f'{i}: 0 0 1' for i in range(len(vertices))),
             f'FACES {len(faces)}', *(f'{i}: -1 0 4 3 3 0 4 ' + ' '.join(f'{v},0' for v in face) for i, face in enumerate(faces)),
             'FACE NORMALS', *(f'{i}: 0 0 1' for i in range(len(faces))),
             'SECTION: HIERARCHYDEF', f'HIERARCHY NODES {len(KYLE)}']
    for i, (name, parent, (x, y, z)) in enumerate(KYLE):
        children = [j for j, node in enumerate(KYLE) if node[1] == i]
        siblings = [j for j, node in enumerate(KYLE) if node[1] == parent and j > i]
        lines.append(f'{i}: 0x0 0x0 {0 if i == 0 else -1} {parent} {children[0] if children else -1} '
                     f'{siblings[0] if siblings else -1} {len(children)} {x!r} {y!r} {z!r} 0 0 0 0 0 0 '
                     f"{hip if name == 'k_hip' else name}")
    return '\n'.join(lines) + '\n'


def kyle_key(name, drop, frames=4):
    """Every joint at rest, except that the hip sits ``drop`` low and both thighs push up into it by as
    much: the fault of the stock saber KEYs."""
    tracks = [(index, [entry(0, (x, y, z - drop if index == HIP else z + drop if index in THIGHS else z))])
              for index, (_, _, (x, y, z)) in enumerate(KYLE)]
    return key(name, tracks, joints=len(KYLE), frames=frames)


def rig_3do(nodes):
    """Hand-written 3DO 2.1 text of (name, parent, mesh) nodes at the origin, over a lower and an upper box."""
    lines = ['SECTION: HEADER', '3DO 2.1', 'SECTION: MODELRESOURCE', 'MATERIALS 0', 'SECTION: GEOMETRYDEF',
             'RADIUS 1', 'INSERT OFFSET 0 0 0', 'GEOSETS 1', 'GEOSET 0', 'MESHES 2']
    for index, (name, (vertices, faces)) in enumerate((('lower', box((-R, -D, -H), (R, D, O))),
                                                       ('upper', box((-R, -D, -O), (R, D, H))))):
        lines += [f'MESH {index}', f'NAME {name}', 'RADIUS 1', 'GEOMETRYMODE 4', 'LIGHTINGMODE 3', 'TEXTUREMODE 3',
                  f'VERTICES {len(vertices)}', *(f'{i}: {x!r} {y!r} {z!r} 0' for i, (x, y, z) in enumerate(vertices)),
                  'TEXTURE VERTICES 1', '0: 0 0', 'VERTEX NORMALS', *(f'{i}: 0 0 1' for i in range(len(vertices))),
                  f'FACES {len(faces)}',
                  *(f'{i}: -1 0 4 3 3 0 4 ' + ' '.join(f'{v},0' for v in face) for i, face in enumerate(faces)),
                  'FACE NORMALS', *(f'{i}: 0 0 1' for i in range(len(faces)))]
    lines += ['SECTION: HIERARCHYDEF', f'HIERARCHY NODES {len(nodes)}']
    for i, (name, parent, mesh) in enumerate(nodes):
        children = [j for j, node in enumerate(nodes) if node[1] == i]
        siblings = [j for j, node in enumerate(nodes) if node[1] == parent and j > i]
        lines.append(f'{i}: 0x0 0x0 {mesh} {parent} {children[0] if children else -1} '
                     f'{siblings[0] if siblings else -1} {len(children)} 0 0 0 0 0 0 0 0 0 {name}')
    return '\n'.join(lines) + '\n'


# The KEYs' own rig, and a model that hangs its torso from an extra slot.
OWNER_RIG = (('root', -1, -1), ('hip', 0, 0), ('torso', 0, 1))
PICKER_RIG = (('root', -1, -1), ('hip', 0, 0), ('torso', 3, 1), ('carrier', 0, -1))


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def report_json(text):
    return json.loads(text.as_string().split('Complete report (plain data):\n', 1)[1])


class AuditPanelTests(SceneTestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.clear_state()
        self.addCleanup(self.clear_state)
        self.reports = []

    @staticmethod
    def clear_state():
        for text in list(bpy.data.texts):
            bpy.data.texts.remove(text)
        scene = bpy.context.scene
        if app.kSavedColorType in scene:
            del scene[app.kSavedColorType]

    def add_object(self, name, vertices, faces, parent=None):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(vertices, [], faces)
        mesh.uv_layers.new()
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        setattr(obj, kModel3doGeometryMode, 'Texture')
        obj.parent = parent
        return obj

    def select(self, obj):
        for other in bpy.context.selected_objects:
            other.select_set(False)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)

    def grid(self, size=25):
        vertices = [(0.01 * x, 0.01 * y, 0.0) for y in range(size) for x in range(size)]
        faces = [(r * size + c, r * size + c + 1, (r + 1) * size + c + 1, (r + 1) * size + c)
                 for r in range(size - 1) for c in range(size - 1)]
        obj = self.add_object('grid', vertices, faces)
        self.select(obj)
        return obj

    def boxes(self):
        """hip (root) carries the lower box; torso, its child, the upper box; hand hangs off torso."""
        hip = self.add_object('hip', *box((-R, -D, -H), (R, D, O)))
        torso = self.add_object('torso', *box((-R, -D, -O), (R, D, H)), parent=hip)
        hand = self.add_object('hand', *box((-R / 2, -D / 2, H), (R / 2, D / 2, H + 0.01)), parent=torso)
        for index, obj in enumerate((hip, torso, hand)):
            obj.sith_model3do_hnode_idx = index
        self.select(torso)
        return hip, torso, hand

    def report(self, kinds, message):
        self.reports.append((kinds, message))

    def run_operator(self, cls, context=None, **values):
        operator = SimpleNamespace(report=self.report, **values)
        for name in ('_audit', '_reseat'):
            if hasattr(cls, name):
                setattr(operator, name, MethodType(getattr(cls, name), operator))
        return cls.execute(operator, context or bpy.context)

    def check(self, **options):
        values = dict(target='JKDF2', absolute_uv=True, export_vert_colors=False, sync_mesh_list=True,
                      bake_pivots=False, detail_levels=1)
        values.update(options)
        return self.run_operator(app.CheckRetailLimits, **values)

    def export_bytes(self, root, tag, name='model.3do'):
        """Export into its own folder: the file name is part of the 3DO header."""
        path = self.folder / tag / name
        path.parent.mkdir()
        export3do(root, str(path), Model3doFileVersion.Version2_1, True, False, True)
        return path.read_bytes()

    # Panel and registration

    def test_panel_and_operators_are_registered_in_the_sith_tab(self):
        panel = bpy.types.VIEW3D_PT_sith_audits
        self.assertEqual((panel.bl_space_type, panel.bl_region_type, panel.bl_category, panel.bl_label),
                         ('VIEW_3D', 'UI', 'Sith', 'Sith Audits'))
        for name in ('check_retail_limits', 'colour_pieces', 'restore_colours', 'audit_files', 'audit_slot_ownership',
                     'reseat_keys'):
            with self.subTest(operator=name):
                self.assertTrue(getattr(bpy.ops.sith, name).get_rna_type().description)
        self.assertIn('can take minutes', app.AuditFiles.__doc__)
        properties = bpy.ops.sith.audit_files.get_rna_type().properties
        self.assertEqual((properties['step'].default, properties['reference'].default, properties['zero_rotations'].default),
                         (2.0, 'REST', True))
        self.assertIn('kystand1', properties['reference_key'].description)
        self.assertIs(properties['to_end'].default, False)
        self.assertIn('FRAMES itself', properties['to_end'].description)
        ownership = bpy.ops.sith.audit_slot_ownership.get_rna_type()
        self.assertIn('bind by slot number', ownership.description)
        self.assertEqual({name: ownership.properties[name].default for name in
                          ('model_member', 'reference_model', 'puppet', 'key_directory', 'key_files', 'body_nodes',
                           'body_slots')}, dict.fromkeys(('model_member', 'reference_model', 'puppet', 'key_directory',
                                                          'key_files', 'body_nodes', 'body_slots'), ''))
        reseat = bpy.ops.sith.reseat_keys.get_rna_type()
        for phrase in ('only for KEYs that change', 'only into the Output Folder', 'every model in that install',
                       'before and after on the same KEYs and step', "Kyle's hip layout only",
                       'before adding custom tracks'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, reseat.description)
        properties = reseat.properties
        self.assertEqual((properties['seats'].default, properties['stand_key'].default, properties['stand_frame'].default,
                          properties['check_written'].default, properties['output_directory'].default),
                         ('KEY', 'kystand1.key', 0.0, True, ''))
        self.assertAlmostEqual(properties['waist_tuck'].default, 0.0025, places=7)
        self.assertEqual(properties['waist_lift'].default, 0.0)

    # Check Retail Limits

    def test_check_counts_the_model_export_would_write_without_writing_a_file(self):
        obj = self.grid()
        meshes, objects = len(bpy.data.meshes), len(bpy.data.objects)
        vertices = [tuple(v.co) for v in obj.data.vertices]
        with mock.patch.object(model3doWriter, 'save3do', side_effect=AssertionError('the check wrote a file')):
            self.assertEqual(self.check(), {'FINISHED'})
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual((len(bpy.data.meshes), len(bpy.data.objects)), (meshes, objects))
        self.assertEqual([tuple(v.co) for v in obj.data.vertices], vertices)
        warnings = [message for kinds, message in self.reports if kinds == {'WARNING'}]
        self.assertEqual(warnings[:2], [
            "Mesh 0 'grid' has 625 vertices; JKDF2 allows 512 per mesh (113 over) in geoset 0",
            "Mesh 0 'grid' has 576 faces; JKDF2 allows 512 per mesh (64 over) in geoset 0"])
        self.assertIn("Report: 'grid - Retail Limits'", warnings[-1])
        report = report_json(bpy.data.texts['grid - Retail Limits'])
        # The same counts as auditing the file the exporter writes with the same options.
        self.export_bytes(obj, 'exported', 'grid.3do')
        exported = auditBudget(load3do(self.folder / 'exported' / 'grid.3do')[0])
        self.assertEqual(report['issue_counts'], exported['issue_counts'])
        self.assertEqual(report['geosets'], exported['geosets'])

    def test_check_options_follow_the_export_dialog(self):
        obj = self.add_object('triangle', [(0, 0, 0), (1, 0, 0), (0, 1, 0)], [(0, 1, 2)])
        self.select(obj)
        self.assertEqual(self.check(detail_levels=4, target='MOTS'), {'FINISHED'})
        self.assertEqual(self.reports[-1][0], {'INFO'})
        self.assertIn('Within the MOTS retail limits', self.reports[-1][1])
        report = report_json(bpy.data.texts['triangle - Retail Limits'])
        self.assertEqual((report['status'], report['target'], report['geoset_count']), ('within_limits', 'MOTS', 4))
        properties = bpy.ops.sith.check_retail_limits.get_rna_type().properties
        export = bpy.ops.export_scene.sith_3do.get_rna_type().properties
        for name in ('absolute_uv', 'export_vert_colors', 'sync_mesh_list', 'bake_pivots', 'detail_levels'):
            with self.subTest(option=name):
                self.assertEqual((properties[name].name, properties[name].default),
                                 (export[name].name, export[name].default))

    def test_check_needs_a_selected_model_and_reuses_only_its_own_text(self):
        bpy.context.view_layer.objects.active = None
        self.assertEqual(self.check(), {'CANCELLED'})
        self.assertEqual(self.reports[-1][0], {'ERROR'})
        self.grid()
        user = bpy.data.texts.new('grid - Retail Limits')
        user.from_string('my notes')
        self.check()
        self.check()
        self.assertEqual(user.as_string(), 'my notes')
        self.assertEqual(sorted(t.name for t in bpy.data.texts), ['grid - Retail Limits', 'grid - Retail Limits.001'])

    # Colour Pieces and Restore Colours

    def view_context(self, color_type='TEXTURE'):
        space = SimpleNamespace(type='VIEW_3D', shading=SimpleNamespace(color_type=color_type, type='SOLID'))
        context = bpy.context
        return SimpleNamespace(active_object=context.active_object, selected_objects=context.selected_objects,
                               view_layer=context.view_layer, scene=context.scene, space_data=space, screen=None), space

    def test_colour_pieces_changes_only_viewport_colours_and_restore_is_exact(self):
        hip, torso, hand = self.boxes()
        originals = {}
        for i, obj in enumerate((hip, torso, hand)):
            obj.color = (0.1 + i / 7, 0.2, 0.3 + i / 11, 0.4)
            originals[obj.name] = tuple(obj.color)
        before = self.export_bytes(hip, 'before')
        context, space = self.view_context()
        self.assertEqual(self.run_operator(app.ColourPieces, context, by='NODE'), {'FINISHED'})
        model = makeModel3doFromObj('boxes', hip, hierarchyOnly=True)
        expected = pieceColours(model, by='node')
        for node, colour in zip(model.meshHierarchy, expected):
            with self.subTest(node=node.name):
                linear = [app._srgb_to_linear(c) for c in colour['rgb']]
                for got, want in zip(node.obj.color, (*linear, 1.0)):
                    self.assertAlmostEqual(got, want, places=6)
        self.assertEqual(space.shading.color_type, 'OBJECT')
        self.assertEqual(bpy.context.scene[app.kSavedColorType], 'TEXTURE')
        self.assertEqual(self.export_bytes(hip, 'coloured'), before)
        # A second run (by rigid part) keeps the first originals.
        self.assertEqual(self.run_operator(app.ColourPieces, context, by='PART'), {'FINISHED'})
        self.assertEqual(self.run_operator(app.RestoreColours, context), {'FINISHED'})
        self.assertEqual({obj.name: tuple(obj.color) for obj in (hip, torso, hand)}, originals)
        self.assertEqual(space.shading.color_type, 'TEXTURE')
        self.assertFalse(any(app.kSavedObjectColor in obj for obj in bpy.data.objects))
        self.assertNotIn(app.kSavedColorType, bpy.context.scene)
        self.assertEqual(self.export_bytes(hip, 'restored'), before)

    def test_restore_leaves_a_colour_mode_the_user_changed_and_reports_nothing_to_do(self):
        context, _ = self.view_context()
        self.assertEqual(self.run_operator(app.RestoreColours, context), {'CANCELLED'})
        self.assertEqual(self.reports[-1], ({'INFO'}, 'No colours to restore'))
        self.boxes()
        context, space = self.view_context()
        self.run_operator(app.ColourPieces, context, by='NODE')
        space.shading.color_type = 'MATERIAL'
        self.assertEqual(self.run_operator(app.RestoreColours, context), {'FINISHED'})
        self.assertEqual(space.shading.color_type, 'MATERIAL')
        self.assertNotIn(app.kSavedColorType, bpy.context.scene)

    def test_colour_pieces_round_trip_in_the_real_context(self):
        hip, _, _ = self.boxes()
        space = app._view3d_space(bpy.context)      # a real SpaceView3D when the session has a screen
        mode = space.shading.color_type if space is not None else None
        colour = tuple(hip.color)
        self.assertEqual(self.run_operator(app.ColourPieces, by='PART'), {'FINISHED'})
        self.assertIn(app.kSavedObjectColor, hip)
        if space is not None:
            self.assertEqual(space.shading.color_type, 'OBJECT')
            self.assertEqual(app.kSavedColorType in bpy.context.scene, mode != 'OBJECT')
        self.assertEqual(self.run_operator(app.RestoreColours), {'FINISHED'})
        self.assertEqual(tuple(hip.color), colour)
        self.assertNotIn(app.kSavedObjectColor, hip)
        self.assertNotIn(app.kSavedColorType, bpy.context.scene)
        if space is not None:
            self.assertEqual(space.shading.color_type, mode)

    # Audit Files

    def write_files(self):
        hip, _, _ = self.boxes()
        model = self.folder / 'boxes.3do'
        export3do(hip, str(model), Model3doFileVersion.Version2_1, False, False, True)
        keys = self.folder / 'key'
        keys.mkdir()
        saveKey(key('stand.key', [(0, [entry(0)]), (1, [entry(0)])]), keys / 'stand.key', 'synthetic')
        saveKey(key('still.key', [(0, [entry(0)]), (1, [entry(0)])]), keys / 'still.key', 'synthetic')
        saveKey(key('lift.key', [(0, [entry(0)]), (1, [entry(0), entry(2, (0.0, 0.0, 0.004))])]), keys / 'lift.key',
                'synthetic')
        files = {path: digest(path) for path in self.folder.rglob('*') if path.is_file()}
        return model, keys, files

    def audit(self, model, **options):
        values = dict(filepath=str(model), key_directory='', key_files='', step=1.0, to_end=False, joint_gaps=True,
                      seat_offsets=True, floor_contact=True, key_lint=True, reference='REST',
                      reference_key='kystand1.key', reference_frame=0.0, zero_rotations=True, move_size=0.065,
                      crouch_keys='kycrchgn.key, kycrchbk.key', lint_target='JKDF2')
        values.update(options)
        return self.run_operator(app.AuditFiles, **values)

    def test_audit_files_writes_one_report_per_check_and_changes_no_file(self):
        model, keys, files = self.write_files()
        self.assertEqual(self.audit(model), {'FINISHED'})
        self.assertEqual(files, {path: digest(path) for path in self.folder.rglob('*') if path.is_file()})
        gaps = report_json(bpy.data.texts['boxes.3do - Joint Gaps'])
        self.assertEqual(gaps['status'], 'review')
        self.assertEqual({row['name'] for row in gaps['keys'] if row['poses_with_daylight']}, {'lift.key'})
        seats = report_json(bpy.data.texts['boxes.3do - Seat Offsets'])
        self.assertEqual((seats['status'], seats['findings'][0]['key']), ('off_seat', 'lift.key'))
        floor = report_json(bpy.data.texts['boxes.3do - Floor Contact'])
        self.assertAlmostEqual(floor['floor'], -0.07, places=9)
        lint = report_json(bpy.data.texts['boxes.3do - KEY Lint'])
        self.assertEqual(set(lint['keys']), {'lift.key', 'stand.key', 'still.key'})
        self.assertEqual(lint['status'], 'review')   # synthetic track names differ from the model's
        message = self.reports[-1][1]
        self.assertTrue(message.startswith('Joint Gaps: review, Seat Offsets: off_seat, Floor Contact: '), message)
        text = bpy.data.texts['boxes.3do - Joint Gaps'].as_string()
        self.assertIn('Reference: rest pose', text)
        self.assertIn('0 of 3 joint frames differ from rest', text)
        self.assertIn(gaps['reference_diagnostic']['advice'], text)

    def test_audit_files_subset_and_reference_key(self):
        model, keys, _ = self.write_files()
        result = self.audit(model, key_directory=str(keys), key_files='lift.key, STILL.KEY', reference='KEY',
                            reference_key='stand.key', floor_contact=False, key_lint=False)
        self.assertEqual(result, {'FINISHED'})
        gaps = report_json(bpy.data.texts['boxes.3do - Joint Gaps'])
        self.assertEqual([row['name'] for row in gaps['keys']], ['lift.key', 'still.key'])
        self.assertIn('stand.key frame 0: KEY positions with zero rotation', gaps['parameters']['reference'])
        self.assertNotIn('boxes.3do - Floor Contact', bpy.data.texts)

    def test_audit_files_through_last_frame_samples_the_end_of_the_last_interval(self):
        model, keys, _ = self.write_files()
        # On its seat at every whole frame; the last entry's delta lifts the torso over the last interval.
        late = entry(9)
        late.flags, late.deltaPosition = KeyframeFlag.PositionChange, Vector3f(0.0, 0.0, 0.004)
        saveKey(key('late.key', [(0, [entry(0)]), (1, [entry(0), late])]), keys / 'late.key', 'synthetic')
        options = dict(key_files='late.key', joint_gaps=False, floor_contact=False, key_lint=False)
        self.assertEqual(self.audit(model, **options), {'FINISHED'})
        text = bpy.data.texts['boxes.3do - Seat Offsets']
        self.assertEqual(report_json(text)['status'], 'on_seat')
        self.assertIn('Step: 1 frames\n', text.as_string())
        self.assertEqual(self.audit(model, to_end=True, **options), {'FINISHED'})
        seats = report_json(text)
        self.assertEqual(seats['status'], 'off_seat')
        self.assertEqual((seats['findings'][0]['key'], seats['findings'][0]['frame']), ('late.key', 10.0))
        self.assertAlmostEqual(seats['findings'][0]['offset'], 0.004, places=6)
        self.assertIs(seats['parameters']['toEnd'], True)
        self.assertIn('Step: 1 frames, through the last frame\n', text.as_string())
        self.assertEqual(self.audit(model, to_end=True, key_files='late.key', seat_offsets=False, key_lint=False),
                         {'FINISHED'})
        gaps = report_json(bpy.data.texts['boxes.3do - Joint Gaps'])
        self.assertIs(gaps['parameters']['toEnd'], True)
        self.assertEqual(gaps['totals']['poses'], 11)
        self.assertIs(report_json(bpy.data.texts['boxes.3do - Floor Contact'])['to_end'], True)

    # Slot Ownership

    def write_roles(self):
        roles = self.folder / 'roles'
        keys = roles / 'key'
        keys.mkdir(parents=True)
        (roles / 'owner.3do').write_text(rig_3do(OWNER_RIG))
        (roles / 'picker.3do').write_text(rig_3do(PICKER_RIG))
        for name, offset in (('fidget.key', 0.01), ('fire.key', 0.02), ('hold.key', 0.0)):
            saveKey(key(name, [(3, [entry(0, (offset, 0.0, 0.0))])], joints=4), keys / name, 'synthetic')
        (roles / 'picker.pup').write_text('Mode=0\nstand HOLD.KEY 0 0 0\nMode=1, BasedOn=0\nfidget fidget.key 32 1 1\n')
        files = {path: digest(path) for path in roles.rglob('*') if path.is_file()}
        return roles, keys, files

    def ownership(self, model, **options):
        values = dict(filepath=str(model), model_member='', reference_model=str(Path(model).parent / 'owner.3do'),
                      puppet='', key_directory='', key_files='', body_nodes='', body_slots='')
        values.update(options)
        return self.run_operator(app.AuditSlotOwnership, **values)

    def test_slot_ownership_reports_tracks_that_move_foreign_body_and_changes_no_file(self):
        roles, keys, files = self.write_roles()
        self.assertEqual(self.ownership(roles / 'picker.3do'), {'FINISHED'})
        self.assertEqual(files, {path: digest(path) for path in roles.rglob('*') if path.is_file()})
        text = bpy.data.texts['picker.3do - Slot Ownership']
        report = report_json(text)
        self.assertEqual((report['status'], report['keys_checked']), ('conflict', 3))
        self.assertEqual([(f['key'], f['slot'], f['new_body_slots']) for f in report['findings']],
                         [('fidget.key', 3, [2]), ('fire.key', 3, [2])])
        kinds, message = self.reports[-1]
        self.assertEqual(kinds, {'WARNING'})
        self.assertIn('conflict (2 foreign_body_motion) over 3 KEYs', message)
        content = text.as_string()
        self.assertIn('KEYs: 3 checked (0 from the puppet, 3 named)', content)
        self.assertIn('fire.key: slot 3 (n3, here carrier): foreign_body_motion; body slots it now moves: 2', content)
        # The KEYs' own rig is clear, and the report goes to its own text.
        self.assertEqual(self.ownership(roles / 'owner.3do', key_files='fire.key'), {'FINISHED'})
        self.assertEqual(self.reports[-1][0], {'INFO'})
        self.assertEqual(report_json(bpy.data.texts['owner.3do - Slot Ownership'])['status'], 'clear')

    def test_slot_ownership_reads_a_puppet_named_keys_and_a_packed_model(self):
        roles, keys, _ = self.write_roles()
        self.assertEqual(self.ownership(roles / 'picker.3do', puppet=str(roles / 'picker.pup')), {'FINISHED'})
        text = bpy.data.texts['picker.3do - Slot Ownership']
        report = report_json(text)
        self.assertEqual((report['keys_checked'], [f['key'] for f in report['findings']]), (2, ['fidget.key']))
        self.assertIn('KEYs: 2 checked (2 from the puppet, 0 named)', text.as_string())
        self.assertEqual(self.ownership(roles / 'picker.3do', puppet=str(roles / 'picker.pup'), key_files='FIRE.KEY'),
                         {'FINISHED'})
        report = report_json(text)
        self.assertEqual((report['keys_checked'], [f['key'] for f in report['findings']]), (3, ['fidget.key', 'fire.key']))
        raw = (roles / 'picker.3do').read_bytes()
        gob = roles / 'roles.gob'
        gob.write_bytes(struct.pack('<4sII', b'GOB ', 20, 12 + len(raw)) + raw
                        + struct.pack('<III128s', 1, 12, len(raw), b'3DO\\world\\Picker.3do'))
        self.assertEqual(self.ownership(gob, model_member='3do/world/picker.3do', key_files='fire.key'), {'FINISHED'})
        # A packed model's report is named by its internal path: a GOB can hold one name in two folders.
        packed = next(t for t in bpy.data.texts if t[app.kAuditReportText] == '3do/world/picker.3do - Slot Ownership')
        self.assertIsNot(packed, text)
        report = report_json(packed)
        self.assertEqual(report['status'], 'conflict')
        self.assertEqual(report['model']['path'], '3DO/world/Picker.3do')
        self.assertIn(f'Model: {gob} : 3do/world/picker.3do', packed.as_string())

    def test_slot_ownership_declared_body_and_refusals(self):
        roles, keys, _ = self.write_roles()
        (roles / 'prop.3do').write_text(rig_3do(OWNER_RIG + (('blade', 2, 1),)))
        self.assertEqual(self.ownership(roles / 'prop.3do', key_files='fire.key'), {'FINISHED'})
        text = bpy.data.texts['prop.3do - Slot Ownership']
        self.assertEqual(report_json(text)['status'], 'review')
        self.assertEqual(self.ownership(roles / 'prop.3do', key_files='fire.key', body_nodes='Blade'), {'FINISHED'})
        self.assertEqual(report_json(text)['status'], 'conflict')
        self.assertIn('Declared body: blade (3)', text.as_string())
        self.assertEqual(self.ownership(roles / 'prop.3do', key_files='fire.key', body_slots='3'), {'FINISHED'})
        self.assertEqual(report_json(text)['status'], 'conflict')
        before = text.as_string()
        gob = roles / 'empty.gob'
        gob.write_bytes(struct.pack('<4sII', b'GOB ', 20, 12) + struct.pack('<I', 0))
        cases = [dict(filepath=str(keys / 'fire.key')), dict(reference_model=''),
                 dict(reference_model=str(roles / 'missing.3do')), dict(key_directory=str(roles / 'missing')),
                 dict(key_files='other.key'), dict(puppet=str(roles / 'missing.pup')), dict(body_slots='three'),
                 dict(body_nodes='tail'), dict(model_member='3do/prop.3do'),
                 dict(filepath=str(gob)), dict(filepath=str(gob), model_member='3do/prop.3do')]
        for options in cases:
            with self.subTest(options=options):
                self.reports.clear()
                self.assertEqual(self.ownership(roles / 'prop.3do', **{'key_files': 'fire.key', **options}), {'CANCELLED'})
                self.assertEqual(self.reports[-1][0], {'ERROR'})
        self.assertEqual(text.as_string(), before)

    def test_audit_files_refuses_bad_inputs_before_auditing(self):
        model, keys, _ = self.write_files()
        cases = [dict(filepath=str(keys / 'lift.key')), dict(key_directory=str(self.folder / 'missing')),
                 dict(key_files='other.key'), dict(key_files='../key/lift.key'),
                 dict(joint_gaps=False, seat_offsets=False, floor_contact=False, key_lint=False),
                 dict(reference='KEY', reference_key='missing.key')]
        for options in cases:
            with self.subTest(options=options):
                self.reports.clear()
                self.assertEqual(self.audit(model, **options), {'CANCELLED'})
                self.assertEqual(self.reports[-1][0], {'ERROR'})
        self.assertFalse([t for t in bpy.data.texts if t.name.startswith('boxes.3do')])

    def test_key_names_that_differ_only_in_case_are_refused_where_selected(self):
        model, keys, _ = self.write_files()
        (keys / 'LIFT.KEY').write_bytes((keys / 'lift.key').read_bytes())
        if sum(path.name.casefold() == 'lift.key' for path in keys.iterdir()) < 2:
            self.skipTest('case-insensitive file system: LIFT.KEY is lift.key')
        before = self.files()
        clash = 'KEY names differ only in case: LIFT.KEY, lift.key'
        for options in (dict(), dict(key_files='lift.key'), dict(key_files='still.key, Lift.Key')):
            with self.subTest(audit=options):
                self.reports.clear()
                self.assertEqual(self.audit(model, **options), {'CANCELLED'})
                self.assertEqual(self.reports[-1], ({'ERROR'}, f'Cannot audit the files: {clash}'))
        for options in (dict(), dict(key_files='LIFT.key')):
            with self.subTest(reseat=options):
                self.reports.clear()
                self.assertEqual(self.reseat(model, **options), {'CANCELLED'})
                self.assertEqual(self.reports[-1], ({'ERROR'}, f'Cannot reseat the KEYs: {clash}'))
        self.assertFalse((self.folder / 'reseated').exists())
        self.assertEqual(self.files(), before)
        self.assertFalse(bpy.data.texts)
        # A selection without the shared name runs on the files it names.
        self.assertEqual(self.audit(model, key_files='still.key', floor_contact=False, key_lint=False), {'FINISHED'})
        gaps = report_json(bpy.data.texts['boxes.3do - Joint Gaps'])
        self.assertEqual([row['name'] for row in gaps['keys']], ['still.key'])

    # Reseat KEYs

    def kyle_files(self, hip='k_hip'):
        """A Kyle-named 3DO and its 'key' folder: the stand KEY, a still KEY and a saber-like KEY."""
        model = self.folder / 'kyle.3do'
        model.write_text(kyle_3do(hip), encoding='utf-8')
        keys = self.folder / 'key'
        keys.mkdir()
        for name, drop, frames in (('kystand1.key', 0.0, 1), ('still.key', 0.0, 4), ('saber.key', 0.004, 4)):
            saveKey(kyle_key(name, drop, frames), keys / name, 'synthetic')
        return model, keys

    def files(self):
        return {path: digest(path) for path in self.folder.rglob('*') if path.is_file()}

    def reseat(self, model, **options):
        values = dict(filepath=str(model), key_directory='', key_files='', seats='KEY', stand_key='kystand1.key',
                      stand_frame=0.0, waist_tuck=0.0025, waist_lift=0.0, check_written=True,
                      output_directory=str(self.folder / 'reseated'))
        values.update(options)
        return self.run_operator(app.ReseatKeys, **values)

    def test_reseat_keys_writes_only_the_changed_keys_into_the_output_folder(self):
        model, keys = self.kyle_files()
        before = self.files()
        output = self.folder / 'reseated'
        self.assertEqual(self.reseat(model), {'FINISHED'})
        self.assertEqual({path: value for path, value in self.files().items() if output not in path.parents}, before)
        self.assertEqual([path.name for path in output.iterdir()], ['saber.key'])
        self.assertEqual(self.reports[-1][0], {'INFO'})
        self.assertIn(f"Wrote 1 reseated KEYs to '{output}': saber.key", self.reports[-1][1])
        report = report_json(bpy.data.texts['kyle.3do - KEY Reseat'])
        self.assertEqual((report['status'], report['seats'], report['changed_keys'], report['unchanged_keys']),
                         ('reseated', 'kystand1.key frame 0', ['saber.key'], 2))
        self.assertEqual((report['per_key']['saber.key']['hip_rule'], report['per_key']['saber.key']['check']),
                         ('applied', 'pass'))
        # The same bytes that reseatKeyFiles writes with the dialog's defaults.
        direct = self.folder / 'direct'
        keyReseat.reseatKeyFiles(load3do(model)[0], sorted(keys.iterdir()), direct, standKeyPath=keys / 'kystand1.key')
        self.assertEqual((output / 'saber.key').read_bytes(), (direct / 'saber.key').read_bytes())

        # Model rest positions are an explicit choice; a second run never replaces a written KEY.
        self.assertEqual(self.reseat(model, seats='REST', output_directory=str(self.folder / 'rest')), {'FINISHED'})
        self.assertEqual(report_json(bpy.data.texts['kyle.3do - KEY Reseat'])['seats'], 'model rest positions')
        written = digest(output / 'saber.key')
        self.assertEqual(self.reseat(model, waist_lift=0.0015), {'CANCELLED'})
        self.assertIn('never replaces a file', self.reports[-1][1])
        self.assertEqual(digest(output / 'saber.key'), written)

    def test_reseat_keys_refuses_the_key_folder_and_any_folder_where_it_could_replace_a_file(self):
        model, keys = self.kyle_files()
        taken = self.folder / 'taken'
        taken.mkdir()
        (taken / 'SABER.KEY').write_text('a KEY of the same name', encoding='utf-8')
        (self.folder / 'notes.txt').write_text('a file, not a folder', encoding='utf-8')
        before = self.files()
        cases = [(dict(output_directory=str(keys)), 'is the KEY folder'),
                 (dict(output_directory=str(keys) + '/'), 'is the KEY folder'),
                 (dict(output_directory=str(taken / '..' / 'key')), 'is the KEY folder'),
                 (dict(key_directory=str(keys), output_directory=str(keys)), 'is the KEY folder'),
                 (dict(output_directory=str(taken)), 'already holds saber.key; Reseat KEYs never replaces a file'),
                 (dict(output_directory=str(self.folder / 'notes.txt')), 'is a file'),
                 (dict(output_directory=''), 'Choose an Output Folder'),
                 (dict(output_directory='reseated'), 'must be an absolute path'),
                 (dict(stand_key=''), 'Give the Stand KEY File'),
                 (dict(stand_key='missing.key'), 'Stand KEY not found'),
                 (dict(key_files='other.key'), "no file named 'other.key'"),
                 (dict(filepath=str(keys / 'saber.key')), 'Select an existing .3do file')]
        for options, message in cases:
            with self.subTest(options=options):
                self.reports.clear()
                self.assertEqual(self.reseat(model, **options), {'CANCELLED'})
                self.assertEqual(self.reports[-1][0], {'ERROR'})
                self.assertIn(message, self.reports[-1][1])
        self.assertEqual(self.files(), before)
        self.assertFalse((self.folder / 'reseated').exists())
        self.assertFalse([t for t in bpy.data.texts if t.name.endswith('KEY Reseat')])

    def test_reseat_keys_needs_kyle_names_and_reports_a_failed_check_as_an_error(self):
        model, _ = self.kyle_files(hip='pelvis')
        self.assertEqual(self.reseat(model), {'CANCELLED'})
        self.assertIn("0 nodes named 'k_hip'", self.reports[-1][1])
        self.assertFalse((self.folder / 'reseated').exists())   # a refused run leaves nothing behind
        model.write_text(kyle_3do(), encoding='utf-8')
        real = keyReseat.reseatKeyFiles

        def failing(*args, **kwargs):
            report = real(*args, **kwargs)
            report['check']['failed_keys'] = ['saber.key']
            report['status'] = 'fail'
            return report

        with mock.patch.object(keyReseat, 'reseatKeyFiles', side_effect=failing):
            self.assertEqual(self.reseat(model), {'FINISHED'})
        self.assertEqual(self.reports[-1][0], {'ERROR'})
        self.assertIn('The check failed for saber.key: do not install them', self.reports[-1][1])
