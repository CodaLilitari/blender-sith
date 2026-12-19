# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless numerical fixtures. Run in an isolated Python process with bpy."""
import json
import math
import unittest

try:
    import bpy
except ImportError:
    bpy = None
else:
    if __package__:
        from . import character_geometry as cg
    else:
        import character_geometry as cg


def mesh(name, points, faces):
    data = bpy.data.meshes.new(name)
    data.from_pydata(points, [], faces)
    obj = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(obj)
    return obj


def sweep(obj, key, values):
    for i, value in enumerate(values):
        key.value = value
        bpy.context.view_layer.update()
        yield str(i)


@unittest.skipUnless(bpy and bpy.app.background, "requires background bpy")
class GeometryTests(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = bpy.context.scene
        scene.unit_settings.system = 'METRIC'
        scene.unit_settings.scale_length = .001  # one Blender unit = one mm
        self.obj = mesh("Head", [(-1, 0, 0), (1, 0, 0), (0, 0, 1), (0, 0, -1)],
                        [(0, 1, 2), (1, 0, 3)])
        self.obj.shape_key_add(name='Basis')
        self.key = self.obj.shape_key_add(name='Blink', from_mix=False)
        self.key.value = 0.
        self.key.data[2].co.z = -1
        for name, ids in {'top': [2], 'bottom': [3], 'left': [0], 'right': [1], 'allowed': [2]}.items():
            self.obj.vertex_groups.new(name=name).add(ids, 1., 'REPLACE')
        bpy.context.view_layer.update()

    def check(self, audit, opts, values, status='review'):
        result = audit([self.obj], sweep(self.obj, self.key, values), opts)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result['status'], status)
        return result

    def test_collapse_and_inversion(self):
        a = self.check(cg.audit_deformation, {}, [0, .5, 1])
        self.assertEqual(a['sample_count'], 3)
        self.assertEqual(a['counts_across_samples']['collapsed'], 1)
        self.assertEqual(a['counts_across_samples']['normal_reversal'], 1)
        self.key.data[2].co.z = 4
        self.key.value = 0
        b = self.check(cg.audit_deformation, {'stretch_limit': 2.5}, [1.])
        self.assertEqual(b['counts_across_samples']['stretched_edges'], 2)
        self.assertAlmostEqual(b['max_stretch'], math.sqrt(17/2))

    def test_existing_degeneracy_counted_once(self):
        self.obj.data.vertices[3].co.z = 0
        self.obj.data.shape_keys.key_blocks[0].data[3].co.z = 0
        self.obj.data.update()
        bpy.context.view_layer.update()
        r = self.check(cg.audit_deformation, {}, [0., 0., 0.])
        self.assertEqual(r["degenerate_triangles_at_reference"], 1)
        self.assertEqual(r["counts_across_samples"]["collapsed"], 0)

    def test_rigid_turn(self):
        def turn():
            self.obj.rotation_euler.z = math.pi
            self.obj.location.x += 5
            bpy.context.view_layer.update()
            yield "turn"
        self.assertEqual(cg.audit_deformation([self.obj], turn(), {})['status'], "passed")

    def test_intersection_uses_world_coordinates(self):
        cloth = mesh("Shirt", [(0, -1, .4), (0, 1, .4), (.2, 0, .6)], [(0, 1, 2)])
        def crossing():
            for z in (4, 0, 3):
                cloth.location.z = z
                bpy.context.view_layer.update()
                yield f"at {z}"
        result = cg.audit_intersections([self.obj, cloth], crossing(), {'pairs': [['Head', 'Shirt']]})
        self.assertEqual(result['status'], 'review')
        self.assertEqual(result['pairs'][0]['contact_samples'], 1)
        self.assertEqual(result['pairs'][0]['peak_sample'], 'at 0')
        self.assertEqual(result['pairs'][0]['examples'], [[0, 0]])
        json.dumps(result, allow_nan=False)
        result = cg.audit_intersections([self.obj, cloth], ['clear'], {'pairs': [['Head', 'Shirt']]})
        self.assertEqual(result['status'], 'passed')

    def test_expression_closure_leaks_and_asymmetry(self):
        regions = {'upper_lid_left': 'top', 'lower_lid_left': 'bottom', 'allowed': 'allowed',
                   'left_eye': 'left', 'right_eye': 'right'}
        opts = {'regions': regions}
        a = self.check(cg.inspect_expression, opts, [1.], 'passed')
        self.assertEqual(a['peak_outside_allowed'], 0)
        self.assertAlmostEqual(a['peak_displacement_mm'], 2., places=5)
        self.assertAlmostEqual(a['worst'][0]['left_lid']['closure_fraction'], 1)
        self.key.value = 0
        self.key.data[0].co.x += .5
        b = self.check(cg.inspect_expression, opts, [1.])
        self.assertEqual(b['peak_outside_allowed'], 1)
        self.assertAlmostEqual(b['max_eye_travel_difference_mm'], .5)

    def test_equal_travel_in_opposite_directions_is_not_a_matching_gaze(self):
        self.key.data[0].co.x += .5
        self.key.data[1].co.x -= .5
        result = self.check(cg.inspect_expression,
                            {"regions": {"left_eye": "left", "right_eye": "right"}}, [1.])
        self.assertAlmostEqual(result["max_eye_travel_difference_mm"], 0.)
        self.assertAlmostEqual(result["max_eye_vector_difference_mm"], 1.)

    def test_bounds_and_invalid_inputs(self):
        for pairs in ([], [['Head', 'Head']], [['Head', 'Ghost']]):
            with self.assertRaises(ValueError):
                cg.audit_intersections([self.obj], ['a'], {'pairs': pairs})
        for opts in ({'mesh': 'missing'}, {'regions': {'left_eye': 'left'}}, {'regions': {'allowed': 'missing'}},
                     {'regions': {'typo': 'top'}}, {'tolerance_mm': float('nan')}):
            with self.assertRaises(ValueError):
                cg.inspect_expression([self.obj], ['a'], opts)
        for bad in ([], [''] , ['x']*257):
            with self.assertRaises(ValueError):
                cg.inspect_expression([self.obj], bad, {})
        result = self.check(cg.inspect_expression, {}, [0.]*20)
        self.assertEqual(len(result['worst']), 16)
        self.assertIsNone(result['peak_outside_allowed'])
        with self.assertRaises(ValueError):
            cg.audit_deformation([self.obj], ['a'], {'stretch_limit': float('inf')})

    def test_topology_change_rejected(self):
        def subdivide():
            self.obj.modifiers.new("Subdivide", "SUBSURF")
            bpy.context.view_layer.update()
            yield "subdivided"
        with self.assertRaisesRegex(ValueError, "Topology"):
            cg.audit_deformation([self.obj], subdivide(), {})


if __name__ == '__main__':
    unittest.main()
