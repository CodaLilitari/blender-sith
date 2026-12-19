# SPDX-License-Identifier: GPL-3.0-or-later
"""Numerical checks for the optional background character worker.

Each caller supplies an iterable that poses the staged model before yielding a
sample label. The reference is the evaluated model *before* the first yield.
All geometry here is read-only. Distances use the scene's Blender unit scale.
"""
from collections import Counter
import math

import bpy
from mathutils.bvhtree import BVHTree
import numpy as np


_MAX_ELEMENTS = 1_000_000
_MAX_SAMPLES = 256
_MAX_ROWS = 16


def _number(options, name, default, minimum):
    v = options.get(name, default)
    if type(v) not in (int, float) or not math.isfinite(v) or v < minimum:
        raise ValueError(f"Invalid {name}")
    return float(v)


def _objects(meshes):
    if not 1 <= len(meshes) <= 128 or any(m.type != 'MESH' for m in meshes):
        raise ValueError("Expected 1 to 128 mesh objects")
    lookup = {m.name: m for m in meshes}
    if len(lookup) != len(meshes):
        raise ValueError("Duplicate object names")
    return lookup


def _samples(samples):
    count = 0
    for count, label in enumerate(samples, 1):
        if count > _MAX_SAMPLES or not isinstance(label, str) or not 0 < len(label) <= 256:
            raise ValueError("Invalid sample count or label")
        yield label
    if not count:
        raise ValueError("At least one sample is required")


def _array(seq, prop, n, dtype=np.int32):
    data = np.empty((len(seq), n), dtype=dtype)
    seq.foreach_get(prop, data.ravel())
    return data


def _pose(meshes, reference=None):
    """World positions in mm. Freeze neutral triangulation across quad flex."""
    unit = 1000.0 * bpy.context.scene.unit_settings.scale_length
    dg = bpy.context.evaluated_depsgraph_get()
    out = {}
    nvert = ntri = 0
    for obj in meshes:
        ev = obj.evaluated_get(dg)
        m = ev.data
        nvert += len(m.vertices)
        ntri += len(m.loop_triangles)
        if not len(m.vertices) or max(nvert, ntri) > _MAX_ELEMENTS or len(m.edges) > 3 * _MAX_ELEMENTS:
            raise ValueError("Empty mesh or evaluated geometry exceeds the character budget")
        matrix = np.asarray(ev.matrix_world, dtype=float)
        points = _array(m.vertices, "co", 3, np.float32)
        p = (points @ matrix[:3, :3].T + matrix[:3, 3]) * unit
        if not np.isfinite(p).all() or not math.isfinite(unit) or unit <= 0:
            raise ValueError(f"Invalid evaluated coordinates for {obj.name}")
        edge = _array(m.edges, "vertices", 2)
        loop = _array(m.loops, "vertex_index", 1)
        start = _array(m.polygons, "loop_start", 1)
        if reference is not None:
            p0, tri, e0, l0, s0 = reference[obj.name]
            if (len(p0) != len(p) or not np.array_equal(edge, e0)
                    or not np.array_equal(loop, l0) or not np.array_equal(start, s0)):
                raise ValueError(f"Topology changed at {obj.name}")
        else:
            tri = _array(m.loop_triangles, "vertices", 3)
        out[obj.name] = p, tri, edge, loop, start
    return out


def _length(a):
    return np.linalg.norm(a, axis=1)


def _normals(p, tri):
    a, b, c = p[tri].transpose(1, 0, 2)
    return np.cross(b-a, c-a)


def audit_deformation(meshes, samples, options):
    """Flag local stretch and collapse, plus changes in triangle orientation."""
    _objects(meshes)
    limit = _number(options, 'stretch_limit', 2.0, 1.0)
    ref = _pose(meshes)
    totals = Counter()
    reference_count = 0
    worst = []
    peak = 0.0
    for count, label in enumerate(_samples(samples), 1):
        for name, (p, triangles, edges, _, _) in _pose(meshes, ref).items():
            if not len(triangles):
                raise ValueError(f"Deformation requires triangles on {name}")
            p0 = ref[name][0]
            # Remove whole-object rotation. A bent limb can still rotate a normal
            # through 90 degrees without the surface turning inside out.
            left, _, right = np.linalg.svd((p-p.mean(0)).T @ (p0-p0.mean(0)))
            if np.linalg.det(left @ right) < 0:
                left[:, -1] *= -1
            n0 = _normals(p0, triangles)
            n = _normals(p, triangles) @ (left @ right)
            a0, a = _length(n0), _length(n)
            x, y = edges.T
            d0, d = _length(p0[x]-p0[y]), _length(p[x]-p[y])
            stretch = np.divide(d, d0, out=np.zeros_like(d), where=d0 > 1.e-10)
            i = int(stretch.argmax())
            peak = max(peak, float(stretch[i]))
            flags = {
                "degenerate_reference": a0 <= 1.e-10,
                "collapsed": (a0 > 1.e-10) & (a < .01*a0),
                "normal_reversal": (a >= .01*a0) & ((n*n0).sum(1) < 0),
                "stretched_edges": stretch > limit,
            }
            issues = {k: int(v.sum()) for k, v in flags.items()}
            if count == 1:
                reference_count += issues["degenerate_reference"]
            totals.update({k: v for k, v in issues.items() if k != "degenerate_reference"})
            if any(issues.values()):
                worst.append({"mesh": name, "sample": label, **issues,
                              "max_stretch": float(stretch[i]), "longest_ratio_edge": edges[i].tolist(),
                              "triangle_examples": {k: np.flatnonzero(flags[k])[:5].tolist()
                                                    for k in ("collapsed", "normal_reversal", "degenerate_reference")}})
                worst.sort(key=lambda r: (r["collapsed"], r["stretched_edges"], r["normal_reversal"],
                                          r["max_stretch"]), reverse=True)
                del worst[_MAX_ROWS:]
    return {"status": "review" if reference_count or any(totals.values()) else "passed", "sample_count": count,
            "degenerate_triangles_at_reference": reference_count,
            "counts_across_samples": dict(totals), "max_stretch": peak, "stretch_limit": limit,
            "worst": worst, "limitations": "Fixed neutral triangles. Area below 1% flags collapse. "
            "Normal reversal after rigid alignment is a lead only, especially on articulated limbs."}


def _blocks(geo):
    # .overlap materializes every pair. Cap a single call at 256 x 256
    # possible contacts, even on coincident or malformed triangle soups.
    p, tri = geo[:2]
    if not len(tri):
        raise ValueError("Intersections require triangles on each mesh")
    blocks = []
    for start in range(0, len(tri), 256):
        faces = tri[start:start+256]
        ids, index = np.unique(faces.ravel(), return_inverse=True)
        points = p[ids]
        blocks.append((points.min(0), points.max(0), start,
                       BVHTree.FromPolygons(points.tolist(), index.reshape(-1, 3).tolist(),
                                            all_triangles=True)))
    return blocks


def audit_intersections(meshes, samples, options):
    """BVH surface contact among named object pairs only."""
    lookup = _objects(meshes)
    pairs = options.get("pairs")
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= 8:
        raise ValueError("Supply 1 to 8 explicit mesh pairs")
    used = {}
    visited = set()
    rows = []
    for pair in pairs:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(not isinstance(n, str) or n not in lookup for n in pair)
                or pair[0] == pair[1] or frozenset(pair) in visited):
            raise ValueError("Expected unique pairs of two distinct known meshes")
        used.update({n: lookup[n] for n in pair})
        visited.add(frozenset(pair))
        rows.append({"pair": list(pair), "contact_samples": 0, "max_triangle_pairs": 0,
                     "peak_sample": None, "examples": []})
    work = 0
    for count, label in enumerate(_samples(samples), 1):
        blocks = {n: _blocks(v) for n, v in _pose(used.values()).items()}
        for row in rows:
            A, B = (blocks[n] for n in row["pair"])
            work += len(A)*len(B)
            if work > 2_000_000:
                raise ValueError("Pair budget exceeded. Reduce mesh density, pairs or samples.")
            low, high = np.array([b[0] for b in B]), np.array([b[1] for b in B])
            contacts, hits = 0, []
            for lo, hi, start, tree in A:
                for j in np.flatnonzero(((lo <= high) & (hi >= low)).all(1)):
                    _, _, offset, other = B[j]
                    overlaps = tree.overlap(other)
                    contacts += len(overlaps)
                    hits.extend([[i+start, k+offset] for i, k in overlaps[:5-len(hits)]])
                    if contacts > 100_000:
                        raise ValueError("Over 100000 triangle contacts. Reduce mesh density or split pair.")
            if contacts:
                row["contact_samples"] += 1
                if contacts > row["max_triangle_pairs"]:
                    row.update(max_triangle_pairs=contacts, peak_sample=label, examples=hits)
    return {"status": "review" if any(r["contact_samples"] for r in rows) else "passed",
            "sample_count": count, "pairs": rows, "limitations": "BVH surface overlaps per evaluated "
            "triangle pair. Touching may be intentional. Containment, coplanar surfaces, self-contact "
            "and between-frame crossings may be missed."}

_GROUP_PAIRS = (("left_eye", "right_eye"), ("upper_lid_left", "lower_lid_left"),
                ("upper_lid_right", "lower_lid_right"))


def _landmarks(obj, regions, n):
    valid = {"allowed"} | {k for pair in _GROUP_PAIRS for k in pair}
    if not isinstance(regions, dict) or not set(regions) <= valid:
        raise ValueError("Unsupported expression region")
    for left, right in _GROUP_PAIRS:
        if (left in regions) != (right in regions):
            raise ValueError(f"Specify both {left} and {right}")
        if left in regions and regions[left] == regions[right]:
            raise ValueError(f"Use different groups for {left} and {right}")
    if not regions:
        return {}
    if len(obj.data.vertices) != n:
        raise ValueError("Vertex groups require the source and evaluated mesh topology to match")
    result = {}
    for key, name in regions.items():
        if not isinstance(name, str) or not name or name not in obj.vertex_groups:
            raise ValueError(f"Missing vertex group for {key}")
        idx = obj.vertex_groups[name].index
        ids = [v.index for v in obj.data.vertices if any(g.group == idx and g.weight > 0 for g in v.groups)]
        if not ids:
            raise ValueError(f"Empty vertex group for {key}")
        result[key] = ids
    return result


def _lid_gap(points, landmarks, side):
    top = points[landmarks["upper_lid_"+side]].mean(0)
    bottom = points[landmarks["lower_lid_"+side]].mean(0)
    return float(np.linalg.norm(top-bottom))


def inspect_expression(meshes, samples, options):
    """Measure paired movements on a fixed pose using named landmark groups."""
    lookup = _objects(meshes)
    name = options.get("mesh", "")
    if name == "":
        candidates = [obj for obj in meshes if obj.data.shape_keys and len(obj.data.shape_keys.key_blocks) > 1]
        if len(candidates) == 1:
            name = candidates[0].name
        elif len(lookup) == 1:
            name = meshes[0].name
    if not isinstance(name, str) or name not in lookup:
        raise ValueError("Supply the name of one expression mesh")
    obj = lookup[name]
    tolerance = _number(options, "tolerance_mm", 0.05, 0)
    ref = _pose([obj])
    p0 = ref[name][0]
    groups = _landmarks(obj, options.get("regions", {}), len(p0))
    outside = np.ones(len(p0), dtype=bool)
    outside[groups.get("allowed", [])] = False
    lids = {side: _lid_gap(p0, groups, side) for side in ("left", "right") if "upper_lid_"+side in groups}
    peak, leak, asym, mismatch = 0.0, 0, 0.0, 0.0
    rows = []
    for count, label in enumerate(_samples(samples), 1):
        p = _pose([obj], ref)[name][0]
        delta = p-p0
        distance = _length(delta)
        moved = distance > tolerance
        i = int(distance.argmax())
        row = {"sample": label, "max_displacement_mm": float(distance[i]), "peak_vertex": i,
               "moved_vertices": int(moved.sum())}
        peak = max(peak, float(distance[i]))
        if "allowed" in groups:
            outliers = np.flatnonzero(moved & outside)
            row.update(outside_allowed=len(outliers), outside_examples=outliers[:6].tolist())
            leak = max(leak, len(outliers))
        if "left_eye" in groups:
            l, r = (delta[groups[k]].mean(0) for k in ("left_eye", "right_eye"))
            diff = abs(float(np.linalg.norm(l)-np.linalg.norm(r)))
            # Compare displacement vectors too. Equal travel can be in opposite directions.
            difference = float(np.linalg.norm(l-r))
            mismatch = max(mismatch, difference)
            row.update(left_eye_delta_mm=l.tolist(), right_eye_delta_mm=r.tolist(),
                       eye_vector_difference_mm=difference,
                       eye_travel_difference_mm=diff,
                       eye_centroid_separation_mm=float(np.linalg.norm(
                           p[groups["left_eye"]].mean(0)-p[groups["right_eye"]].mean(0))))
            asym = max(asym, diff)
        for side, initial in lids.items():
            gap = _lid_gap(p, groups, side)
            row[side+"_lid"] = {"neutral_gap_mm": initial, "gap_mm": gap,
                                "closure_fraction": 1.-gap/initial if initial > 1.e-8 else None}
        rows.append(row)
        rows.sort(key=lambda r: (r.get("outside_allowed", 0), r.get("eye_vector_difference_mm", 0),
                                 r["max_displacement_mm"]), reverse=True)
        del rows[_MAX_ROWS:]
    return {"status": "review" if leak or mismatch > tolerance or peak <= tolerance else "passed",
            "mesh": name, "sample_count": count, "tolerance_mm": tolerance, "peak_displacement_mm": peak,
            "peak_outside_allowed": leak if "allowed" in groups else None,
            "max_eye_travel_difference_mm": asym if "left_eye" in groups else None,
            "max_eye_vector_difference_mm": mismatch if "left_eye" in groups else None,
            "region_vertices": {name: len(indices) for name, indices in groups.items()}, "worst": rows,
            "limitations": "Fixed pose required. World-space distances include object and rig motion. "
            "Only named regions are tested. Eye centroid differences can include intentional convergence. "
            "Upper/lower centroid distance approximates closure, without proving contact."}
