# SPDX-License-Identifier: GPL-3.0-or-later
"""Seams between rigid pieces closed on both pieces (no Blender, no game data)."""
import contextlib
import copy
import os
from unittest.mock import patch
import io
import json
from pathlib import Path
import math
import tempfile
import unittest

import numpy as np

from sith.audit.articulation import auditArticulation
from sith.audit.budget import auditBudget
from sith.audit.pose import PoseLayer, poseModel, posedNodeVertices
from sith.key.key import Key, Keyframe, KeyframeFlag, KeyNode
from sith.key.keyWriter import saveKey
from sith.model.model3do import Mesh3do, Mesh3doFace, Mesh3doNode, Model3do, Model3doGeoSet
from sith.model.model3doLoader import Model3doFileVersion, load3do
from sith.model.model3doWriter import save3do
from sith.model.seamClosures import (CLOSURE_STEPS, REST_VIEWS, closeSeams, closeSeamsFiles, main, pieceSeams,
                                     stillPairs)
from sith.types import Vector2f, Vector3f, Vector4f

RADIUS = 0.02
SIDES = 8


def ring(z, radius=RADIUS, sides=SIDES):
    return [(radius * math.cos(2 * math.pi * k / sides), radius * math.sin(2 * math.pi * k / sides), z)
            for k in range(sides)]


class Builder:
    """A mesh built from polygons wound counter-clockwise seen from outside, with one texture vertex per vertex."""

    def __init__(self, index, name):
        self.mesh = Mesh3do(index, name)
        self.mesh.radius = 0.0
        self.where = {}

    def vertex(self, point):
        key = tuple(round(float(x), 9) for x in point)
        if key not in self.where:
            self.where[key] = len(self.mesh.vertices)
            self.mesh.vertices.append(Vector3f(*key))
            # The texture runs round the tube and along it.
            self.mesh.uvs.append(Vector2f(64.0 * (math.atan2(key[1], key[0]) / math.pi), 640.0 * key[2]))
            self.mesh.vertexColors.append(Vector4f(0.0, 0.0, 0.0, 1.0))
            length = math.sqrt(sum(x * x for x in key)) or 1.0
            self.mesh.normals.append(Vector3f(*(x / length for x in key)))
            self.mesh.radius = max(self.mesh.radius, length)
        return self.where[key]

    def face(self, points, material=0):
        face = Mesh3doFace()
        face.materialIdx = material
        face.vertexIdxs = [self.vertex(p) for p in points]
        face.uvIdxs = list(face.vertexIdxs)
        a, b, c = (np.array(points[k]) for k in range(3))
        normal = np.cross(b - a, c - a)
        face.normal = Vector3f(*(normal / (np.linalg.norm(normal) or 1.0)))
        self.mesh.faces.append(face)
        return face


def tube(index, name, bottom, top, *, capBottom=False, capTop=False, segments=1, quads=True, skip=()):
    """An eight-sided tube from z = ``bottom`` to ``top``, open at each end unless capped.

    ``skip`` lists side columns left out (an opening down the side).
    """
    b = Builder(index, name)
    heights = [bottom + (top - bottom) * s / segments for s in range(segments + 1)]
    for low, high in zip(heights, heights[1:]):
        lower, upper = ring(low), ring(high)
        for k in range(SIDES):
            if k in skip:
                continue
            n = (k + 1) % SIDES
            if quads:
                b.face([lower[k], lower[n], upper[n], upper[k]])
            else:
                b.face([lower[k], lower[n], upper[n]])
                b.face([lower[k], upper[n], upper[k]])
    if capTop:
        b.face(ring(top))
    if capBottom:
        b.face(list(reversed(ring(bottom))))
    return b.mesh


def cone(index, name, rim, tip):
    """A shallow cone under a rim at z = ``rim`` with its point at z = ``tip`` < ``rim``; faces look down and out."""
    b = Builder(index, name)
    points = ring(rim)
    for k in range(SIDES):
        b.face([points[(k + 1) % SIDES], points[k], (0.0, 0.0, tip)])
    return b.mesh


def assemble(meshes, rows):
    """``rows``: (name, parent, mesh index, position) per hierarchy node, the root first."""
    model = Model3do('seams.3do')
    model.materials = ['a.mat']
    model.radius = 0.5
    model.insertOffset = Vector3f(0.0, 0.0, 0.0)
    geoset = Model3doGeoSet()
    geoset.meshes = list(meshes)
    model.geosets.append(geoset)
    for i, (name, parent, mesh, position) in enumerate(rows):
        node = Mesh3doNode(name)
        node.idx = i
        node.parentIdx = parent
        node.meshIdx = mesh
        node.position = Vector3f(*position)
        node.rotation = Vector3f(0.0, 0.0, 0.0)
        node.pivot = Vector3f(0.0, 0.0, 0.0)
        model.meshHierarchy.append(node)
    model.reorderNodes(requireRoot=True)
    return model


def leg(drop=0.03, segments=1, **lower):
    """root -> thigh (z 0 to 0.1, closed on top) -> calf (z -0.1 to 0, closed below): one shared rim at z = 0.

    The calf's node sits ``drop`` below the rim, so by default the rim is not at either mesh's origin.
    """
    thigh = tube(0, 'thigh', 0.0, 0.1, capTop=True, segments=segments)
    calf = tube(1, 'calf', drop - 0.1, drop, capBottom=True, segments=segments, **lower)
    return assemble([thigh, calf], [('root', -1, -1, (0.0, 0.0, 0.5)), ('thigh', 0, 0, (0.0, 0.0, 0.0)),
                                    ('calf', 1, 1, (0.0, 0.0, -drop))])


def bendKey(model, node, pitch=90.0, name='bend.key'):
    """``node`` turns from its rest rotation to ``pitch`` degrees over 10 frames; every other node holds still."""
    key = Key(name)
    key.numFrames = 11
    key.fps = 15.0
    key.numJoints = len(model.meshHierarchy)
    for i, n in enumerate(model.meshHierarchy):
        track = KeyNode()
        track.idx = i
        track.meshName = n.name
        for frame, angle in ((0.0, 0.0), (10.0, pitch if i == node else 0.0)):
            kf = Keyframe()
            kf.frame = frame
            kf.flags = KeyframeFlag(3)
            kf.position = Vector3f(*n.position)
            kf.orientation = Vector3f(angle, 0.0, 0.0)
            kf.deltaPosition = Vector3f(0.0, 0.0, 0.0)
            kf.deltaRotation = Vector3f((pitch / 10.0) if (i == node and frame == 0.0) else 0.0, 0.0, 0.0)
            track.keyframes.append(kf)
        key.nodes.append(track)
    return key


def showsSurface(model, frames, origin, direction):
    """Whether a viewer at ``origin`` looking along ``direction`` sees a face. A face seen from behind is skipped,
    as the engine skips it (``rdModel3_DrawMesh``), so a look into an open end sees the room."""
    world = posedNodeVertices(model, frames)
    for i, node in enumerate(model.meshHierarchy):
        if node.meshIdx < 0:
            continue
        for face in model.geosets[0].meshes[node.meshIdx].faces:
            p = world[i][list(face.vertexIdxs)]
            for k in range(1, len(p) - 1):
                e1, e2 = p[k] - p[0], p[k + 1] - p[0]
                if np.cross(e1, e2) @ direction >= 0:
                    continue
                h = np.cross(direction, e2)
                det = e1 @ h
                if abs(det) < 1e-18:
                    continue
                t = origin - p[0]
                u = (t @ h) / det
                q = np.cross(t, e1)
                v = (direction @ q) / det
                if u >= 0 and v >= 0 and u + v <= 1 and (e2 @ q) / det > 0:
                    return True
    return False


def openEdgeCount(mesh):
    """Edges with a face on one side only, by position."""
    points = [tuple(round(x, 9) for x in v) for v in mesh.vertices]
    directed = set()
    for face in mesh.faces:
        ids = [points[k] for k in face.vertexIdxs]
        directed.update(zip(ids, ids[1:] + ids[:1]))
    return sum((b, a) not in directed for a, b in directed)


class SeamTests(unittest.TestCase):
    def test_a_shared_rim_is_one_seam(self):
        model = leg()
        self.assertEqual(pieceSeams(model), [{'nodes': [1, 2], 'names': ['thigh', 'calf'], 'shared_edges': SIDES}])

    def test_rims_apart_are_no_seam(self):
        model = leg()
        model.meshHierarchy[2].position = Vector3f(0.0, 0.0, -0.031)
        self.assertEqual(pieceSeams(model), [])
        self.assertEqual(len(pieceSeams(model, weld=2e-3)), 1)

    def test_still_pairs_follow_the_keys(self):
        model = leg()
        self.assertEqual(stillPairs(model, [bendKey(model, 2)], [(1, 2)]), set())
        self.assertEqual(stillPairs(model, [bendKey(model, 1)], [(1, 2)]), {(1, 2)})     # the thigh carries the calf
        self.assertEqual(stillPairs(model, [], [(1, 2)]), {(1, 2)})


class CloseSeamsTests(unittest.TestCase):
    def setUp(self):
        self.model = leg()
        self.key = bendKey(self.model, 2)

    def test_both_pieces_are_closed_with_a_fan_on_their_own_rim(self):
        out, report = closeSeams(self.model, [self.key])
        self.assertEqual(report['status'], 'closed')
        self.assertEqual((report['closures_made'], report['closures_left_open']), (2, 0))
        self.assertEqual((report['faces_added'], report['vertices_added'], report['texture_vertices_added']),
                         (2 * SIDES, 2, 0))
        for closure in report['closures']:
            self.assertTrue(closure['closed_loop'])
            self.assertEqual(closure['edges'], SIDES)
            self.assertEqual(closure['shape'], 'toward the neighbour')
            self.assertAlmostEqual(closure['height_in_rim_radii'], 0.12)
            self.assertAlmostEqual(closure['rim_mean_radius'], RADIUS)
            self.assertEqual(closure['rest_pixels'], 0)
        thigh, calf = out.geosets[0].meshes
        self.assertEqual((openEdgeCount(thigh), openEdgeCount(calf)), (0, 0))
        # Each new vertex lies on the tube's axis, 0.12 radii beyond its piece's rim.
        self.assertEqual(tuple(round(x, 9) for x in thigh.vertices[-1]), (0.0, 0.0, round(-0.12 * RADIUS, 9)))
        self.assertEqual(tuple(round(x, 9) for x in calf.vertices[-1]), (0.0, 0.0, round(0.03 + 0.12 * RADIUS, 9)))
        self.assertEqual(auditBudget(out)['status'], 'within_limits')

    def test_closure_faces_look_away_from_their_piece_and_continue_its_texture(self):
        out, report = closeSeams(self.model, [self.key])
        for closure, outward in zip(report['closures'], (-1.0, 1.0)):
            mesh = out.geosets[0].meshes[closure['mesh']]
            source = self.model.geosets[0].meshes[closure['mesh']]
            for face in mesh.faces[closure['first_face']:]:
                self.assertEqual(len(face.vertexIdxs), 3)
                p = [np.array(tuple(mesh.vertices[k])) for k in face.vertexIdxs]
                self.assertGreater(np.cross(p[1] - p[0], p[2] - p[0])[2] * outward, 0.0)
                self.assertGreater(face.normal.z * outward, 0.0)
                self.assertEqual(face.materialIdx, 0)
                # One row: the closure uses the piece's own texture vertices.
                self.assertTrue(all(k < len(source.uvs) for k in face.uvIdxs))
            self.assertEqual(len(mesh.normals), len(mesh.vertices))
            self.assertEqual(len(mesh.vertexColors), len(mesh.vertices))

    def test_the_input_is_not_changed_and_the_result_loads_back(self):
        before = [(len(m.vertices), len(m.uvs), len(m.faces)) for m in self.model.geosets[0].meshes]
        out, report = closeSeams(self.model, [self.key])
        self.assertEqual(before, [(len(m.vertices), len(m.uvs), len(m.faces)) for m in self.model.geosets[0].meshes])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'closed.3do'
            save3do(out, path, Model3doFileVersion.Version2_1, 'seam closure test')
            back, _ = load3do(path)
        self.assertEqual([len(m.faces) for m in back.geosets[0].meshes], [b[2] + SIDES for b in before])

    def test_pieces_that_never_move_against_each_other_are_left_alone(self):
        out, report = closeSeams(self.model, [bendKey(self.model, 1)])
        self.assertEqual(report['status'], 'unchanged')
        self.assertEqual(report['closures'], [])
        self.assertIn('rest-pose relation', report['seams'][0]['skipped'])
        self.assertEqual([len(m.faces) for m in out.geosets[0].meshes],
                         [len(m.faces) for m in self.model.geosets[0].meshes])
        self.assertEqual(closeSeams(self.model)[1]['status'], 'closed')                  # no KEYs: every seam is closed

    def test_more_rows_make_a_dome_with_its_own_texture_vertices(self):
        out, report = closeSeams(self.model, [self.key], rows=3)
        self.assertEqual(report['status'], 'closed')
        for closure in report['closures']:
            self.assertEqual((closure['vertices_added'], closure['faces_added'], closure['texture_vertices_added']),
                             (2 * SIDES + 1, 5 * SIDES, 4 * SIDES))
        self.assertEqual([openEdgeCount(m) for m in out.geosets[0].meshes], [0, 0])

    def test_triangles_and_quads_close_alike(self):
        report = closeSeams(leg(quads=False), [self.key])[1]
        self.assertEqual((report['status'], report['faces_added']), ('closed', 2 * SIDES))

    def test_a_look_into_the_bent_knee_sees_the_room_before_and_surface_after(self):
        model = leg(drop=0.0)                                # the knee's pivot at the middle of the rim
        key = bendKey(model, 2)
        out, _ = closeSeams(model, [key])
        frames = poseModel(model, (PoseLayer(key, 10.0),), vertices=False).frames        # the calf turned 90 degrees
        calf = frames[2]
        outOfTheCalf = calf[:3, :3] @ np.array([0.0, 0.0, 1.0])
        looks = 0
        for x in (-0.6, -0.3, 0.0, 0.3, 0.6):
            for y in (-0.6, -0.3, 0.0, 0.3, 0.6):
                onRim = calf[:3, :3] @ np.array([x * RADIUS, y * RADIUS, 0.0]) + calf[:3, 3]
                if onRim[2] > calf[2, 3] - 0.2 * RADIUS:     # this part of the calf's end is inside the thigh
                    continue
                looks += 1
                eye = onRim + 0.05 * outOfTheCalf
                self.assertFalse(showsSurface(model, frames, eye, -outOfTheCalf))
                self.assertTrue(showsSurface(out, frames, eye, -outOfTheCalf))
        self.assertEqual(looks, 10)

    def test_the_notch_between_two_closed_ends_stays_daylight_for_the_joint_sweep(self):
        # A documented limit (docs/seam-closures.md): the closures close each piece's end, not the gap that
        # opens between the two ends on the outside of a far bend. The sweep counts any polygon as cover, so it
        # measures that gap and not the open ends. Walls fine enough near the pivot for its anchors.
        model = leg(drop=0.0, segments=5)
        key = bendKey(model, 2)
        out, report = closeSeams(model, [key])
        self.assertEqual(report['status'], 'closed')
        before = auditArticulation(model, [key], step=1.0, toEnd=True)
        after = auditArticulation(out, [key], step=1.0, toEnd=True)
        self.assertEqual((before['totals']['joints_measured'], after['totals']['joints_measured']), (1, 1))
        self.assertGreater(before['totals']['lines'], 0)
        self.assertGreater(after['totals']['lines'], 0)


class RestPoseTests(unittest.TestCase):
    def test_a_closure_that_would_stand_out_through_the_neighbour_is_lowered(self):
        # The neighbour is a shallow cone under the thigh's rim, 0.05 radii deep: a closure 0.12 or 0.06 radii toward
        # it comes out through it, a flat one does not.
        thigh = tube(0, 'thigh', 0.0, 0.1, capTop=True)
        foot = cone(1, 'foot', 0.0, -0.05 * RADIUS)
        model = assemble([thigh, foot], [('root', -1, -1, (0.0, 0.0, 0.5)), ('thigh', 0, 0, (0.0, 0.0, 0.0)),
                                         ('foot', 1, 1, (0.0, 0.0, 0.0))])
        out, report = closeSeams(model)
        thighClosure, footClosure = report['closures']
        self.assertEqual(thighClosure['shape'], 'flat')
        self.assertEqual([step[0] for step in thighClosure['steps_tried']], [0.12, 0.06, 0.0])
        for label, wrong, tested in thighClosure['steps_tried'][:2]:
            self.assertGreater(wrong, max(2, tested // 1000))
        self.assertEqual(thighClosure['steps_tried'][2][1], 0)
        self.assertEqual(footClosure['shape'], 'toward the neighbour')       # up into the thigh, out of sight
        self.assertEqual((thighClosure['rest_pixels'], footClosure['rest_pixels']), (0, 0))

    def test_steps_and_views(self):
        self.assertEqual(CLOSURE_STEPS[0], ('height', 1.0))
        self.assertEqual(len(CLOSURE_STEPS), 12)
        self.assertEqual(len(set(REST_VIEWS)), 12)


class LeftOpenTests(unittest.TestCase):
    def test_a_run_that_does_not_go_round_gets_the_closure_without_its_last_face(self):
        # The calf has no wall in three of its eight columns, so five rim edges are shared, not eight.
        model = leg(skip=(0, 1, 2))
        out, report = closeSeams(model)
        self.assertEqual(report['seams'][0]['shared_edges'], 5)
        self.assertEqual([(c['closed_loop'], c['edges'], c.get('faces_added')) for c in report['closures']],
                         [(False, 5, 5), (False, 5, 5)])

    def test_fewer_shared_edges_than_min_edges_is_not_a_seam(self):
        model = leg(skip=(0, 1, 2, 3, 4, 5))
        out, report = closeSeams(model)
        self.assertEqual(report['status'], 'unchanged')
        self.assertEqual(report['seams'][0]['skipped'], 'fewer than 3 shared edges')
        self.assertEqual(closeSeams(model, minEdges=2)[1]['closures_made'], 2)

    def test_a_mesh_at_a_limit_is_left_open_and_named(self):
        # 512 vertices: the closure's one new vertex would pass the limit.
        thigh = tube(0, 'thigh', 0.0, 0.1, capTop=True, segments=63)
        calf = tube(1, 'calf', -0.07, 0.03, capBottom=True)
        model = assemble([thigh, calf], [('root', -1, -1, (0.0, 0.0, 0.5)), ('thigh', 0, 0, (0.0, 0.0, 0.0)),
                                         ('calf', 1, 1, (0.0, 0.0, -0.03))])
        out, report = closeSeams(model)
        self.assertEqual(report['status'], 'partly_closed')
        left, made = report['closures']
        self.assertIn('over a limit', left['left_open'])
        self.assertEqual((left['name'], made['name'], made['faces_added']), ('thigh', 'calf', SIDES))
        self.assertEqual((len(out.geosets[0].meshes[0].vertices), len(out.geosets[0].meshes[0].faces)), (512, 505))
        self.assertEqual((auditBudget(model)['status'], auditBudget(out)['status']), ('within_limits', 'within_limits'))
        self.assertEqual(closeSeams(model, target='IJIM')[1]['status'], 'closed')         # no sourced limit there

    def test_the_longest_run_is_closed_first_when_the_mesh_has_room_for_one(self):
        # The calf has no wall in columns 0 and 5: the rim is shared along four edges and along two. The thigh has room
        # for four more faces.
        thigh = tube(0, 'thigh', 0.0, 0.1, capTop=True, segments=31, quads=False)        # 496 triangles and a lid
        lid = thigh.faces[-1]
        for _ in range(11):                                                              # 508 faces
            again = Mesh3doFace()
            again.materialIdx, again.normal = 0, lid.normal
            again.vertexIdxs, again.uvIdxs = list(lid.vertexIdxs), list(lid.uvIdxs)
            thigh.faces.append(again)
        calf = tube(1, 'calf', -0.07, 0.03, capBottom=True, skip=(0, 5))
        model = assemble([thigh, calf], [('root', -1, -1, (0.0, 0.0, 0.5)), ('thigh', 0, 0, (0.0, 0.0, 0.0)),
                                         ('calf', 1, 1, (0.0, 0.0, -0.03))])
        out, report = closeSeams(model, minEdges=2)
        onThigh = [(c['edges'], c.get('faces_added'), 'left_open' in c) for c in report['closures'] if c['name'] == 'thigh']
        self.assertEqual(onThigh, [(4, 4, False), (2, None, True)])
        self.assertEqual(len(out.geosets[0].meshes[0].faces), 512)

    def test_a_lid_with_every_vertex_on_its_rim_is_closed_on_its_back(self):
        # Neither side of a flat lid is away from it, and the engine does not draw its back. The closure faces
        # against the lid's own face, wherever the mesh's own origin lies: a look up the open tube then sees surface.
        for shift in (0.0, 0.0123):
            thigh = tube(0, 'thigh', 0.0, 0.1)                                           # open at both ends
            lid = Builder(1, 'lid')
            lid.face(ring(0.1 - shift))                                                  # faces up
            model = assemble([thigh, lid.mesh], [('root', -1, -1, (0.0, 0.0, 0.5)), ('thigh', 0, 0, (0.0, 0.0, 0.0)),
                                                 ('lid', 1, 1, (0.0, 0.0, shift))])
            out, report = closeSeams(model)
            closure = next(c for c in report['closures'] if c['name'] == 'lid')
            self.assertEqual((closure['faces_added'], closure['shape']), (SIDES, 'toward the neighbour'))
            mesh = out.geosets[0].meshes[1]
            self.assertLess(mesh.vertices[-1].z, 0.1 - shift)
            self.assertTrue(all(face.normal.z < 0 for face in mesh.faces[closure['first_face']:]))
            frames = poseModel(model, (), vertices=False).frames
            eye, up = np.array([0.3 * RADIUS, 0.2 * RADIUS, 0.4]), np.array([0.0, 0.0, 1.0])
            self.assertFalse(showsSurface(model, frames, eye, up))
            self.assertTrue(showsSurface(out, frames, eye, up))

    def fullThighWithRider(self, riderAt=(0.0, 0.0, 0.0)):
        """A thigh at its vertex limit, a calf, and a small piece on the thigh's node tree that no KEY moves against it."""
        thigh = tube(0, 'thigh', 0.0, 0.1, capTop=True, segments=63)                     # 512 vertices
        calf = tube(1, 'calf', -0.07, 0.03, capBottom=True)
        rider = tube(2, 'thigh_1', 0.1 - riderAt[2], 0.12 - riderAt[2], capTop=True)     # a cuff above the thigh
        return assemble([thigh, calf, rider], [('root', -1, -1, (0.0, 0.0, 0.5)), ('thigh', 0, 0, (0.0, 0.0, 0.0)),
                                               ('calf', 1, 1, (0.0, 0.0, -0.03)), ('thigh_1', 1, 2, riderAt)])

    def test_authored_motion_is_not_lost_to_sampling_or_used_as_a_carrier(self):
        for moving in (2, 3):
            model = leg() if moving == 2 else self.fullThighWithRider()
            key = bendKey(model, 2)
            key.numFrames = 24
            for track in key.nodes:
                if track.idx != moving:
                    continue
                start, end = track.keyframes
                # Hold still for 23 entries. Only the final entry moves.
                track.keyframes.clear()
                for i in range(23):
                    k = copy.copy(start)
                    k.frame = float(i)
                    k.deltaRotation = Vector3f(90.0 if i == 22 else 0.0, 0.0, 0.0)
                    track.keyframes.append(k)
                end.frame = 23.0
                track.keyframes.append(end)
            for samples in (1, 12, 24):
                self.assertFalse(stillPairs(model, [key], [(1, moving)], samples=samples))
            out, report = closeSeams(model, [key])
            if moving == 2:
                self.assertEqual(report['closures_made'], 2)
            else:
                row = next(c for c in report['closures'] if c['name'] == 'thigh')
                self.assertIn('left_open', row)
                self.assertNotIn('carried_by', row)
                self.assertEqual(len(out.geosets[0].meshes[2].faces), len(model.geosets[0].meshes[2].faces))

    def test_inter_entry_deltas_can_move_an_apparently_still_pair(self):
        model = leg()
        key = bendKey(model, 2, 0.0)
        key.nodes[2].keyframes[0].deltaRotation = Vector3f(3.0, 0.0, 0.0)
        self.assertFalse(stillPairs(model, [key], [(1, 2)]))

    def test_motion_in_the_last_interval_makes_a_joint(self):
        # The last entry sits at FRAMES - 1 with the pair on its seat. Only its delta moves the calf, on the way to
        # FRAMES, which the engine plays and where a KEY that holds stops.
        model = leg()
        key = bendKey(model, 2, 0.0)
        key.numFrames = 11                                            # entries at 0 and 10
        self.assertEqual([k.frame for k in key.nodes[2].keyframes], [0.0, 10.0])
        self.assertTrue(stillPairs(model, [key], [(1, 2)]))
        self.assertEqual(closeSeams(model, [key])[1]['closures_made'], 0)
        key.nodes[2].keyframes[-1].deltaRotation = Vector3f(40.0, 0.0, 0.0)
        for samples in (1, 12):
            self.assertFalse(stillPairs(model, [key], [(1, 2)], samples=samples))
        self.assertEqual(closeSeams(model, [key])[1]['closures_made'], 2)

    def test_degenerate_flat_step_is_rolled_back_before_retry(self):
        meshes = []
        for i, z in enumerate((-.04, .04)):
            strip = Builder(i, 'strip%d' % i)
            for j in range(3):
                a, b = .02 * j, .02 * (j + 1)
                points = [(a, 0, 0), (b, 0, 0), (b, 0, z), (a, 0, z)]
                strip.face(points if i else points[::-1])
            meshes.append(strip.mesh)
        model = assemble(meshes, [('root', -1, -1, (0, 0, 0)), ('a', 0, 0, (0, 0, 0)), ('b', 1, 1, (0, 0, 0))])
        def sizes(result):
            return [(len(m.vertices), len(m.normals), len(m.vertexColors), len(m.uvs), len(m.faces))
                    for m in result.geosets[0].meshes]
        for rows in (1, 2):
            with patch('sith.model.seamClosures.CLOSURE_STEPS', (('height', 0.0),)):
                out, report = closeSeams(model, rows=rows)
                self.assertEqual((report['closures_made'], report['faces_added']), (0, 0))
                self.assertEqual(report['closures_left_open'], 2)
                self.assertEqual(sizes(out), sizes(model))
            with patch('sith.model.seamClosures.CLOSURE_STEPS', (('height', 0.0), ('height', 1.0))):
                out, report = closeSeams(model, rows=rows)
            direct, _ = closeSeams(model, rows=rows)
            self.assertEqual(sizes(out), sizes(direct))
            self.assertEqual(report['faces_added'], 6 * (2 * rows - 1))

    def test_output_cannot_replace_the_model_keys_or_puppet(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            model = leg()
            source, key, pup = folder / 'leg.3do', folder / 'bend.key', folder / 'leg.pup'
            save3do(model, source, Model3doFileVersion.Version2_1, 'test')
            saveKey(bendKey(model, 2), key, 'test')
            pup.write_text('mode=0\nstand bend.key 1 2 3\n', encoding='latin1')
            for item in (source, key, pup):
                before = item.read_bytes()
                for choice in ({'keyPaths': [key]}, {'keyDir': folder}):
                    with self.assertRaisesRegex(ValueError, 'input'):
                        closeSeamsFiles(source, item, puppetPath=pup, **choice)
                self.assertEqual(item.read_bytes(), before)
            with self.assertRaisesRegex(ValueError, 'input'):
                closeSeamsFiles(source, key, keyDir=folder)

    def test_output_hard_link_cannot_replace_input(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.3do'
            save3do(leg(), source, Model3doFileVersion.Version2_1, 'test')
            alias = source.with_name('other.3do')
            try:
                os.link(source, alias)
            except OSError as exc:
                self.skipTest(str(exc))
            before = source.read_bytes()
            with self.assertRaisesRegex(ValueError, 'input'):
                closeSeamsFiles(source, alias)
            self.assertEqual(source.read_bytes(), before)

    def test_a_full_piece_hands_its_closure_to_a_piece_that_rides_with_it(self):
        for riderAt in ((0.0, 0.0, 0.0), (0.0, 0.0, 0.037)):
            model = self.fullThighWithRider(riderAt)
            key = bendKey(model, 2)
            out, report = closeSeams(model, [key])
            self.assertEqual(report['status'], 'closed')
            carried = next(c for c in report['closures'] if c['name'] == 'thigh')
            self.assertEqual(carried['carried_by'], {'node': 3, 'name': 'thigh_1', 'mesh': 2})
            self.assertEqual((carried['mesh'], carried['faces_added'], carried['vertices_added']), (2, SIDES, SIDES + 1))
            thigh, calf, rider = out.geosets[0].meshes
            before = model.geosets[0].meshes
            self.assertEqual((len(thigh.vertices), len(thigh.faces)), (len(before[0].vertices), len(before[0].faces)))
            self.assertEqual(len(rider.faces), len(before[2].faces) + SIDES)
            self.assertEqual(auditBudget(out)['status'], 'within_limits')
            # The carried closure stands where the thigh's own would: its last vertex on the axis, 0.12 radii under
            # the thigh's rim, whatever the rider's own origin.
            frames = poseModel(out, (), vertices=False)
            world = posedNodeVertices(out, frames.frames)[3][-1]
            np.testing.assert_allclose(world, [0.0, 0.0, 0.5 - 0.12 * RADIUS], atol=1e-9)
            self.assertEqual(len(rider.normals), len(rider.vertices))
            self.assertEqual(len(rider.vertexColors), len(rider.vertices))
            self.assertTrue(all(max(face.uvIdxs) < len(rider.uvs) for face in rider.faces))
            # A look up into the thigh's end, from under the part of it the bent calf has left, sees surface now.
            bent = poseModel(model, (PoseLayer(key, 10.0),), vertices=False).frames
            eye, up = np.array([0.0, 0.5 * RADIUS, 0.5 - 0.5 * RADIUS]), np.array([0.0, 0.0, 1.0])
            if showsSurface(model, bent, eye, up):
                eye[1] = -eye[1]                                                         # the calf swung to this side
            self.assertFalse(showsSurface(model, bent, eye, up))
            self.assertTrue(showsSurface(out, bent, eye, up))

    def test_without_a_riding_piece_the_full_mesh_stays_open(self):
        model = self.fullThighWithRider()
        report = closeSeams(model)[1]                                                    # no KEYs: nothing is known to ride
        left = next(c for c in report['closures'] if c['name'] == 'thigh')
        self.assertTrue(left['left_open'].endswith('texture vertices)'))
        self.assertNotIn('carried_by', left)
        # KEYs that move the cuff against the thigh: it does not ride, and the report says no piece had room.
        report = closeSeams(model, [bendKey(model, 2), bendKey(model, 3, name='cuff.key')])[1]
        left = next(c for c in report['closures'] if c['name'] == 'thigh')
        self.assertIn('over a limit', left['left_open'])
        self.assertNotIn('carried_by', left)

    def test_only_the_puppet_s_keys_decide_what_moves(self):
        # A KEY the puppet never plays moves the cuff. Read with the others it makes the cuff a joint, and the full
        # thigh's closure has nowhere to go; read by the puppet's list it is ignored and the cuff carries the closure.
        model = self.fullThighWithRider()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / 'keys').mkdir()
            save3do(model, folder / 'leg.3do', Model3doFileVersion.Version2_1, 'seam closure test')
            saveKey(bendKey(model, 2, name='bend.key'), folder / 'keys' / 'bend.key', 'seam closure test')
            saveKey(bendKey(model, 3, name='other.key'), folder / 'keys' / 'other.key', 'seam closure test')
            (folder / 'leg.pup').write_text('mode=0\nstand bend.key 1 2 3\nwalk absent.key 1 2 3\n', encoding='latin1')
            results = []
            for extra in ([], ['--puppet', str(folder / 'leg.pup')]):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    code = main([str(folder / 'leg.3do'), str(folder / 'out.3do'),
                                 '--keys', str(folder / 'keys')] + extra)
                results.append((code, json.loads(stream.getvalue())))
            (allCode, allKeys), (pupCode, pupKeys) = results
            self.assertEqual((allCode, allKeys['status'], allKeys['keys']), (1, 'partly_closed', 2))
            self.assertEqual((pupCode, pupKeys['status'], pupKeys['keys']), (0, 'closed', 1))
            self.assertEqual(pupKeys['puppet_keys_not_found'], ['absent.key'])
            self.assertEqual(sum('carried_by' in c for c in pupKeys['closures']), 1)
            back, _ = load3do(folder / 'out.3do')
            self.assertEqual(auditBudget(back)['status'], 'within_limits')

    def test_files_in_files_out_with_named_keys_and_a_puppet(self):
        # The same body through closeSeamsFiles, with the KEYs named one by one as a job's snapshot names them.
        model = self.fullThighWithRider()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / 'keys').mkdir()
            save3do(model, folder / 'leg.3do', Model3doFileVersion.Version2_1, 'seam closure test')
            source = (folder / 'leg.3do').read_bytes()
            saveKey(bendKey(model, 2, name='bend.key'), folder / 'keys' / 'Bend.KEY', 'seam closure test')
            saveKey(bendKey(model, 3, name='other.key'), folder / 'keys' / 'other.key', 'seam closure test')
            (folder / 'leg.pup').write_text('mode=0\nstand bend.key 1 2 3\nwalk absent.key 1 2 3\n', encoding='latin1')
            paths = sorted((folder / 'keys').iterdir())
            report = closeSeamsFiles(folder / 'leg.3do', folder / 'out.3do', keyPaths=paths,
                                     puppetPath=folder / 'leg.pup', comment='closed in a test')
            self.assertEqual((report['status'], report['keys'], report['puppet_keys_not_found']),
                             ('closed', 1, ['absent.key']))                               # Bend.KEY is bend.key
            self.assertEqual(report['written'], str(folder / 'out.3do'))
            self.assertIn('closed in a test', (folder / 'out.3do').read_text(encoding='latin1').splitlines()[0])
            self.assertEqual((folder / 'leg.3do').read_bytes(), source)
            back, version = load3do(folder / 'out.3do')
            self.assertEqual(version, Model3doFileVersion.Version2_1)
            self.assertEqual(auditBudget(back)['status'], 'within_limits')
            # Without the puppet both named KEYs are read, and the cuff is a joint again.
            both = closeSeamsFiles(folder / 'leg.3do', folder / 'both.3do', keyPaths=paths)
            self.assertEqual((both['status'], both['keys']), ('partly_closed', 2))
            self.assertNotIn('puppet_keys_not_found', both)
            # A model with nothing to close is not written.
            again = closeSeamsFiles(folder / 'out.3do', folder / 'again.3do', keyPaths=paths,
                                    puppetPath=folder / 'leg.pup')
            self.assertEqual((again['status'], again['written']), ('unchanged', None))
            self.assertFalse((folder / 'again.3do').exists())
            with self.assertRaisesRegex(ValueError, 'not both'):
                closeSeamsFiles(folder / 'leg.3do', folder / 'x.3do', keyDir=folder / 'keys', keyPaths=paths)
            with self.assertRaisesRegex(ValueError, 'puppet needs'):
                closeSeamsFiles(folder / 'leg.3do', folder / 'x.3do', puppetPath=folder / 'leg.pup')
            with self.assertRaisesRegex(ValueError, 'None of the 2 KEYs the puppet lists'):
                closeSeamsFiles(folder / 'leg.3do', folder / 'x.3do', keyPaths=[folder / 'keys' / 'other.key'],
                                puppetPath=folder / 'leg.pup')
            with self.assertRaisesRegex(ValueError, 'given twice'):
                closeSeamsFiles(folder / 'leg.3do', folder / 'x.3do', keyPaths=[paths[0], folder / 'bend.key'])
            self.assertFalse((folder / 'x.3do').exists())

    def test_closing_a_closed_model_again_changes_nothing(self):
        model = leg()
        key = bendKey(model, 2)
        once, first = closeSeams(model, [key])
        twice, second = closeSeams(once, [key])
        self.assertEqual((first['status'], second['status'], second['seams'], second['closures']),
                         ('closed', 'unchanged', [], []))
        self.assertEqual([len(m.faces) for m in twice.geosets[0].meshes], [len(m.faces) for m in once.geosets[0].meshes])

    def test_a_mesh_two_nodes_carry_is_drawn_and_not_closed(self):
        model = leg()
        twin = Mesh3doNode('calf2')
        twin.idx, twin.parentIdx, twin.meshIdx = 3, 1, 1
        twin.position = Vector3f(0.2, 0.0, -0.03)
        twin.rotation = twin.pivot = Vector3f(0.0, 0.0, 0.0)
        model.meshHierarchy.append(twin)
        out, report = closeSeams(model)
        self.assertEqual(report['status'], 'unchanged')
        self.assertEqual(report['shared_meshes'], [{'mesh': 1, 'name': 'calf', 'nodes': [2, 3]}])


if __name__ == '__main__':
    unittest.main()
