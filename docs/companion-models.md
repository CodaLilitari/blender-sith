# Companion models and stretch bands

Two problems the FoC Droideka port ran into (Red, 2026-11-30), and the tools that came out of them:

- **More nodes than one puppet animates.** A KEY can drive node numbers 0 to 63 of one model. The limit
  belongs to one puppet, not to one actor: a second model with its own puppet can ride on the first.
- **Triangles that stretch between bones.** A skinned source stretches a triangle whose corners follow
  different bones. A 3DO node is rigid, so the triangle tears (a fin) or leaves a gap. Bands across the
  stretch, each on a node animated frame by frame, follow it closely.

Neither needs an engine change. Both are plain Python without Blender: `sith.model.companionModel`,
`sith.model.stretchBands`, `sith.model.actorStance` and the audit `sith.audit.hierarchylinks`. Their module
docstrings give the engine rules with the OpenJKDF2 function names.

## Companion models

### What the engine allows

| Rule | Where (OpenJKDF2, reconstructed from retail JK.EXE 1.01) |
| --- | --- |
| One puppet track keeps one entry per node in `aCurKfNodeEntryNums[64]`; KEY tracks address nodes 0 to 63 | `rdPuppet_BuildJointMatrices` (its bound check is marked added) |
| Retail clears one entry per hierarchy node without a bound; past 66 nodes that clears the playing track's KEY pointer | `rdPuppet_ClearTrackNodes` (the bound came with Grim Fandango) |
| Any thing whose template has `puppet=` gets its own puppet, whatever its type | `sithThing_LoadEntry`, `sithPuppet_NewEntry` |
| A PUP needs no modes; `joints` / `end` is enough | `sithAnimClass_LoadPupEntry` |
| `CreateThing(template, marker)` takes the marker's orientation, offset by the difference of insert offsets | `sithThing_CreateThing` |
| `AttachThingToThingEx(part, body, 0x8)` re-places the part from the body whenever the body moves | `sithCollision_MoveThing` (`SITH_ATTACH_NOMOVE`) |
| The part turns with the body only when the body's turn goes through `sithCollision_RotateThing` (physics rotation). `SetThingLook` and the AI's own turning write the body's orientation alone | `sithCollision_RotateThing`, `sithCogFunctionThing_SetThingLook`, `sithAI_Tick` |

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

### In a live NPC

The same pairing works for an AI-driven enemy; the FoC Droideka ran as one in OpenJKDF2 (below). What it took:

- **Play every KEY from the class COG.** Give both PUPs no modes, so the engine never starts a KEY on one model
  alone; start each action on the body and the companion in the same call, from the AI's state.
- **Turn both models in the COG.** The AI turns an actor by writing its orientation, which leaves an attached
  companion where it was. Give the template `maxrotthrust=0` and `SetThingLook` the body and the companion with the
  same vector (toward the direction of travel while moving, toward the target when standing).
- **Stop the AI's movement while standing.** Mode 0x2000 stops the instincts, not `sithAI_Tick`'s movement;
  clear 0x1 too.
- **Run the companion's clock on the companion.** Name the class COG in both templates: the level then holds two
  instances, and the companion's pulse and timer run the droid. Level COGs that name the body never see them
  (a level COG that names a thing without `nolink` receives that thing's pulses and timers).
- **Expect nested messages.** A message caused by a verb inside a handler (a bolt hitting another actor of the
  same class, an explosion) runs at once in the same COG instance, on the same symbols. Store the state and set the
  next timer before such verbs; give firing and dying code their own variables; explode last.
- **Keep state in user data as bit fields.** COG arithmetic is floating point and an assignment keeps the value's
  type, so a division does not truncate; `&` does.
- **Count the COG instances.** `World cogs` counts placed COGs and one instance per template that names a COG; JED
  writes the exact sum. A class COG without a slot is silently absent (`GetThingClassCog` returns -1).

## Standing the model on the floor

An actor stands at `max(insert offset z, size + 0.005)` above the floor (`sithPhysics_GetThingHeight`; for actors
and players the template's `movesize` is ignored). A converted model with its feet at z = 0 floats by that much
unless its root is lowered by it:

```python
from sith.model.actorStance import actorStandHeight, raiseOrigin

height = actorStandHeight(0.08)                            # 0.085 for an actor of size 0.08
body, bodyKeys = raiseOrigin(body, bodyKeys, height)        # insert offset z = height, root and root tracks -height
part, partKeys = raiseOrigin(part, partKeys, height)        # the companion too: same insert offset, same position
```

Every posed vertex moves by exactly `-height` in the thing's frame (`tests/core/test_actor_stance.py`).

`thingFloorHeight` (`sith.audit.ground`) is the same engine rule read from the model's side: the floor's z in the
posed frame, standing or crouching. `actorStandHeight` takes its margin from it, and the raised model is the one for
which `thingFloorHeight(body, 0.08)` is 0, so `auditFloorContact` then measures the feet
against the floor the engine will hold the actor on.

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

### Weighted sources

A soft-skinned source moves a triangle between two bones even when all three corners share their dominant bone:
the corners carry fractions of both. Ride every triangle on its dominant bone first and measure each corner against
the source over every frame; band the ones that leave it by more than your tolerance, together with the stretch
triangles.

- **Share:** `weightShares(weights, A, B)` gives each corner's share of bone A against bone B. A and B are the
  triangle's two strongest bones.
- **Bands by share:** `weightBandPolygon(shares, lo, hi)` cuts the part of the triangle whose interpolated share
  lies in `[lo, hi]`. With shares of 0 and 1 it is `bandPolygon`.
- **Fit and allocate** as above. Give `allocateBands` a `maxBands`: a pair whose error does not fall with more bands
  (a sliding piston, say) otherwise takes the whole budget.

### Rest frames for clean Euler tracks

`eulerSafeRotation(relative)` picks a node's rest rotation among the 24 axis turns of `restFrame`'s choice: the one
with the smallest largest |pitch| over every frame. A part that spins about one axis then spins in yaw or roll. The
engine interpolates yaw and roll linearly through any angle, while pitch folds at +-90 degrees. Choose frames
parents first: a child's track is relative to its parent's frame.

### Mesh limits

`rdModel3_Load` refuses a mesh past 512 vertices, 768 texture vertices or 512 faces; `sith.audit.budget` holds the
numbers and `sith.model.meshLimits` reads them from it. `chunkTriangles` splits a part along its main axis. The
extra chunks ride on overflow nodes, children of the part's node with the same frame and an identity track.

Pass `textureKeys` (each corner's UV pair, say) to have texture vertices counted as well. A mesh stores one texture
vertex per distinct UV pair, so a part cut along many UV seams can pass 768 while its vertices and faces fit.
Without `textureKeys` the split does not see that; `auditBudget` on the finished part does.

An overflow node raises the model's node count, and the KEYs the model plays were written for the old count.
[Declare JOINTS equal to the node count](modeling-workflow.md#custom-keys): with fewer, retail reads past the
KEY's track array before it checks the bound. It plays, and padding costs nothing.
`sith.key.keyWriter.padKeyFilesJoints64` rewrites text KEYs with `JOINTS 64` into a new folder and leaves `NODES`
and every track as they were; `lintKeyHeader` reports `joints_below_model` for a KEY that was missed
([KEY lint](audits/keylint.md)). Pad everything the puppet plays, stock KEYs included, and ship the padded copies
with the model.

## Checks

| Check | Call |
| --- | --- |
| Child, sibling and child-count columns agree with the parent column; one active root and every active node reached | `auditHierarchyLinks(model)`, `python -m sith.audit.hierarchylinks model.3do`, or the MCP tool `audit_hierarchy_links` |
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
in every live frame, and in held poses added pixels only where the body alone shows openings.

As an NPC (template, AI class and class COG as above, models raised to 0.085), two Droidekas played against
Kyle in JK1MP `m2.jkl` in both editions: they rolled in, deployed, fired, undeployed when he left, redeployed
when he came back and exploded when killed. A trace every half second found the companion at 0.000000 JKU from
the body with identical look vectors in all 268 samples, across all seven states. Retail JK.EXE and gameplay
acceptance were not part of these tests. The case is in the JK/MotS model workflow research.

## Worked example: the SWGOH Droideka

Galaxy of Heroes' `char_droideka_pre` is soft-skinned: 41 bones, 309 soft vertices, 6,386 triangles. Its clips come
out of the bundle through `sith.key.unityClip` (see [Unity clips](unity-clips.md)).

- **Ownership:** 188 triangles span two bones, and 310 more left the source by up to 0.020 JKU on their dominant
  bones. Both kinds were banded by weight share.
- **Nodes:** 60 blend nodes, 4 overflow nodes for parts past 512 faces, and the 41 bones, 106 nodes in all. The body
  holds 64 and a companion 58.
- **Accuracy:** the worst corner was 0.0105 JKU from the source over 297 frames of seven actions, 0.0031 in idle. The
  largest KEY pitch was 53.2 degrees.

As an NPC (the FoC Droideka's COG with the new names and gun offsets, models raised to 0.075 for size 0.07), two of
them went through the whole cycle against Kyle in both editions in OpenJKDF2. The companion stayed at 0.000000 JKU
from the body in all 268 traced samples. Retail JK.EXE was not run.

### Reserved player slot in a JK 2.1 hierarchy

On a strict 2.1 load, the hierarchy audit and importer share the same rule for one
isolated, meshless `$$$dummy` hip. The report keeps both parentless indices in `roots` and
names the unused row in `reserved_slot`. The active hierarchy still starts at row zero.
Leave the reserved slot in place to preserve KEY indices. A second ordinary root, an incoming
link to the slot or a mesh on the slot still fails the audit. Recovery loads and other file
versions receive no exception.
