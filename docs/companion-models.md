# Companion models and stretch bands

Two problems the FoC Droideka port ran into (Red, 2026-11-30), and the tools that came out of them:

- **More nodes than one puppet animates.** A KEY can drive node numbers 0 to 63 of one model. The limit
  belongs to one puppet, not to one actor: a second model with its own puppet can ride on the first.
- **Triangles that stretch between bones.** A skinned source stretches a triangle whose corners follow
  different bones. A 3DO node is rigid, so the triangle tears (a fin) or leaves a gap. Bands across the
  stretch, each on a node animated frame by frame, follow it closely.

Neither needs an engine change. Both are plain Python without Blender: `sith.model.companionModel`,
`sith.model.stretchBands` and the audit `sith.audit.hierarchylinks`. Their module docstrings give the
engine rules with the OpenJKDF2 function names.

## Companion models

### What the engine allows

| Rule | Where (OpenJKDF2, reconstructed from retail JK.EXE 1.01) |
| --- | --- |
| One puppet track keeps one entry per node in `aCurKfNodeEntryNums[64]`; KEY tracks address nodes 0 to 63 | `rdPuppet_BuildJointMatrices` (its bound check is marked added) |
| Retail clears one entry per hierarchy node without a bound; past 66 nodes that clears the playing track's KEY pointer | `rdPuppet_ClearTrackNodes` (the bound came with Grim Fandango) |
| Any thing whose template has `puppet=` gets its own puppet, whatever its type | `sithThing_LoadEntry`, `sithPuppet_NewEntry` |
| A PUP needs no modes; `joints` / `end` is enough | `sithAnimClass_LoadPupEntry` |
| `CreateThing(template, marker)` takes the marker's orientation, offset by the difference of insert offsets | `sithThing_CreateThing` |
| `AttachThingToThingEx(part, body, 0x8)` re-places the part from the body whenever the body moves, and turns it with the body | `sithCollision` (`SITH_ATTACH_NOMOVE`), `sithCollision_RotateThing` |

`sith.audit.budget` keeps an animated model to 64 nodes; that stays the rule for each part.

### Split a model

```python
from sith.model.model3doLoader import load3do
from sith.key.keyLoader import loadKey
from sith.model.companionModel import splitCompanions, companionPup, companionTemplate, companionCog
from sith.audit.hierarchylinks import auditHierarchyLinks
from sith.audit.budget import auditBudget

model, _ = load3do('big.3do')                      # e.g. 100 nodes
keys = [loadKey('big%02d.key' % i) for i in range(7)]
body = list(range(60))                             # the root must be in the body
split = splitCompanions(model, keys, [body, list(range(60, 100))])
for part in split.models:
    assert auditHierarchyLinks(part)['status'] == 'consistent'
    assert auditBudget(part)['status'] == 'within_limits'
```

Each part is a copy of the model with its own nodes, the **carriers** its nodes hang from (ancestors owned by
another part, copied without their mesh), only the meshes its nodes draw, and the whole material list. Each
KEY is divided the same way. Carrier tracks are copied entry for entry, so every node of every part poses
exactly where the whole model would put it (`tests/core/test_companion_model.py` checks this with
`sith.audit.pose`). Markers stay with the body; a companion would raise them a second time.

Keep the carriers few: hang a companion's nodes from one node that both parts share, as close to the root as
the motion allows. For the Droideka that was the rolling node, so the companion carries two rows, the root
and the roll.

### Create and play the companion

```python
companionPup('companion: no modes')               # joints / end
companionTemplate('eddka_parts', 'eddkb.3do', 'eddkb.pup')
# eddka_parts  none  type=cog  model3d=eddkb.3do  puppet=eddkb.pup  collide=0  move=none
companionCog(['eddka%02d.key' % i for i in range(7)],
             [{'template': 'eddka_parts', 'keys': ['eddkb%02d.key' % i for i in range(7)]}],
             bodySymbol='droid')
```

Add the template to the level (its `World templates` count, and the PUP to `World puppets` if that list
is full) and attach the COG to the body thing. At startup it creates each companion on the body and attaches
it with `0x8`. `SendMessageEx(cog, user0, action, priority, flags, 0)` stops the previous tracks and starts
the action on the body and every companion in one call; it returns the body's track. The COG is destroyed
with the body. For one companion and `bodySymbol='droid'` the generated statements are exactly those of
`red_eddka_composite.cog`, which ran in OpenJKDF2 (below).

An AI-driven actor would need the same pairing wherever its class plays a KEY; that is not covered here.

## Stretch bands

```python
import numpy as np
from sith.model.stretchBands import (stretchFaces, bandLimits, bandPolygon, bandStretch, telescopeReach,
                                     fitRigid, restFrame, pyrFromMatrix, halfFrameDrift, allocateBands,
                                     triangleGrid, groupCells)

found = stretchFaces(faces, vertexBone)            # {'two': [(face, A, B)], 'three': [face]}
for face, A, B in found['two']:
    K = 4
    for k in range(K):
        stretch = bandStretch(cornerBones[face], A, 1.0, 0.0, rest[face], frames[face])
        l0, l1 = bandLimits(k, K, reach=telescopeReach(stretch) / K)
        poly = bandPolygon(cornerBones[face], A, l0, l1)          # barycentric rows
        points = poly @ rest[face]                                 # (n, 3) at rest
        R, t, error = fitRigid(points, np.einsum('pk,tkj->tpj', poly, frames[face]))
```

1. **Find** the triangles: `stretchFaces` with each vertex's bone (hard skinning; for weights, the dominant
   bone, or split the triangle first).
2. **Cut** each two-bone triangle into `K` bands across the stretch: `bandLimits`, `bandPolygon`. The weight
   on bone A's corners runs from 1 to 0 across the triangle, so a thin band moves almost rigidly.
3. **Fit** each band's node to the band's source motion at every frame: `fitRigid` (least squares, no
   reflections). Neighbouring triangles of one bone pair may share a node where the error stays small.
4. **Spend the node budget** on the worst fit first: `allocateBands(worst, groups, budget)`.
5. **Telescope** where the source stretches a panel far: `telescopeReach` lets a band reach under its
   neighbours by half its largest stretch beyond 1, at least a quarter of its width. Without it the bands
   pull apart into stripes; with it the far ends of the reaches are not where the source puts them.
6. **Three-bone triangles:** `triangleGrid(8)` and `groupCells(cells, 6)`, one node per group.
7. **Node frames:** origin at the centre of the node's points, rest rotation the inverse of its mean rotation
   relative to its parent (`restFrame`). KEY angles stay small, away from pitch +-90, and the engine's linear
   interpolation of (pitch, yaw, roll) stays near the true rotation (`halfFrameDrift`). Hang the nodes from
   the rolling node, not the root, so the roll stays out of their tracks.

Write the nodes and tracks with the usual `Model3do`, `Mesh3doNode`, `Key` and `KeyNode` objects; `pyrFromMatrix`
gives the (pitch, yaw, roll) of a fitted rotation in the KEY's convention.

## Checks

| Check | Call |
| --- | --- |
| Child, sibling and child-count columns agree with the parent column; one root; every node reached | `auditHierarchyLinks(model)`, or `python -m sith.audit.hierarchylinks model.3do` |
| Each part within the retail limits | `auditBudget(part)` |
| Each part's KEYs consistent with it | `lintKeyHeader(key, part)` |
| Every node where the whole model puts it | `poseModel` on the parts and the source; compare `frames` |
| Interpolation between KEY entries | `halfFrameDrift(track, points)` |

## Worked example: the FoC Droideka

The Empire at War: Forces of Corruption Droideka is hard-skinned; 77 of its triangles span two or three bones.
With them on single bones (37 nodes), the worst corner was 0.0357 JKU off the source over its 238 frames. In
one model, 41 blend nodes (64 in all) brought it to 0.0150. With a companion carrying 62 more, 103 blend
nodes brought it to 0.0081 (0.0162 with the telescoping reaches, which close the stripes). Every plain triangle
stays exact.

In OpenJKDF2 (CodaLilitari/OpenJKDF2-MotS-Fixes `main` 2b0a1f4, Linux agent build, software OpenGL), 75 lineup
runs in both MAT editions loaded and played. The companion was created by the COG above, stayed on the body
in every live frame, and in held poses added pixels only where the body alone shows openings. Retail JK.EXE
and gameplay acceptance were not part of that test. The case is in the JK/MotS model workflow research.
