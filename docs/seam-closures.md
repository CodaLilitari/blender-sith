# Seam closures

`sith.model.seamClosures.closeSeams` closes the open ends of a character's rigid pieces where two
pieces meet, so a bent joint shows surface instead of the room behind the character. It runs without
Blender on the add-on's 3DO and KEY resources and returns a new model and a plain-data report.

## Why it exists

A character converted from a skinned source is cut into rigid pieces where the skin crosses a
joint. Each cut leaves two open rims: the thigh ends in a ring of open edges and the calf begins
with the same ring. Standing still the rims lie on each other and nothing shows. When the knee
bends far, the rims part. The engine skips faces seen from behind (`rdModel3_DrawMesh`), so a look
into either open end passes through the inside of the piece and shows the room: the lower leg
looks detached.

The [joint-gap audit](audits/articulation.md) measures the gap between the two pieces. It counts
every polygon as cover, whichever way it faces, and says so in its limits: an opening seen into an
open shell can be missed. [Reseating](audits/reseat.md) narrows the gap. Neither adds surface.

Coda found where to close on her Empire at War players: the open boundary edges that two pieces
share in the rest pose. Red's research script closed those seams on 69 players in December 2026.
This module is that script on the add-on's own posing, welding and budget code.

## Run it from Python

```python
from sith.audit.articulation import loadKeyFolder
from sith.model.model3doLoader import load3do
from sith.model.model3doWriter import save3do
from sith.model.seamClosures import closeSeams

model, version = load3do('body.3do')
keys = loadKeyFolder('3do/key')                 # the KEYs the model's puppet plays, and no others
closed, report = closeSeams(model, keys)
print(report['status'], report['closures_made'], report['closures_left_open'])
for closure in report['closures']:
    if 'left_open' in closure:
        print(closure['name'], closure['edges'], closure['left_open'])
save3do(closed, 'body-closed.3do', version, 'Seam closures.')
```

From a shell:

```text
python -m sith.model.seamClosures body.3do body-closed.3do --keys 3do/key --puppet misc/pup/ky.pup
```

It prints the report and exits 0 when every closure was made, 1 when some were left open or nothing
was changed. No file is written when nothing changed.

`closeSeamsFiles` does the same from Python, file to file, and returns the report with `written`:

```python
from sith.model.seamClosures import closeSeamsFiles

report = closeSeamsFiles('body.3do', 'body-closed.3do', keyDir='3do/key', puppetPath='misc/pup/ky.pup')
```

It takes `keyDir` or `keyPaths` (KEY files named one by one), and `closeSeams`' options by keyword.

Through the [MCP companion](MCP.md#what-close_seams-writes) the tool `close_seams` runs the same function on
snapshots of allowlisted files and writes the closed model into its job directory:

```json
{"model_path": "/srv/authorized-models/mychar/mychar.3do", "key_dir": "/srv/authorized-models/mychar/key",
 "pup_path": "/srv/authorized-models/stock/ky.pup"}
```

**Which KEYs you give decides what counts as a joint.** Give the KEYs the model's puppet plays and no
others. `--puppet` reads only the KEYs the PUP lists from the folder and reports any it does not
find. If it finds none of them it stops, because the folder is not the one the game loads them from
and with no KEYs every seam would count as a joint. A KEY made for another skeleton has tracks at node numbers that mean something else on this
model. Red's first cohort run read every stock KEY, 146 of them made for other characters, and on 14
of 69 players took the seam between a full piece and its overflow piece for a joint.

## How it works

1. **Seams.** Each hierarchy node's mesh is a piece. A piece's open edges are the edges with a face
   on one side only, welded by position inside the piece. An edge two faces use is closed,
   whichever way they run it, so running the tool on its own result changes nothing. The open
   edges of all pieces are welded
   in the rest pose (`weld`, 0.00002 JK units), and edges two pieces both have are a seam between
   them. A seam of fewer than `minEdges` edges (3) is left. `pieceSeams` lists the seams without
   changing anything.
2. **Joints.** Two pieces that keep their rest-pose relation in every KEY given are not a joint,
   and their seam is left: a split torso, or an overflow piece that rides on its parent.
   `stillPairs` is that test. Each KEY is posed alone at every entry, the clip endpoints and interval midpoints. The end is `FRAMES` itself, where a KEY that holds stops. The initial sample only rules out moving pairs early. With no KEYs every
   seam is closed.
3. **Shape.** Each piece gets its own closure on its own rim. A run of seam edges that goes all the
   way round is closed whole, whoever the neighbours are. A loop shared with several neighbours that
   cannot be closed whole is tried again neighbour by neighbour. Edges that do not go all the way
   round get the same closure without the face from the last vertex back to the first. The closure
   is a fan from the rim to one new vertex (`rows` 1) or a dome of `rows` rows. Its base is the
   rim's own vertices, so there is no crack along the rim.
4. **Texture.** Each column of the closure continues the piece's own face on that rim edge, folded
   back over the edge: the edge keeps its texture vertices and the column narrows to that face's
   next corner. Closure faces copy that face's material, type, modes and colour. With one row no
   texture vertex is added.
5. **Height.** The new vertex is tried at `CLOSURE_STEPS`, in order: `height` (0.12) rim radii
   toward the neighbour, half that, flat, recessed into the piece itself along the rim's normal
   (a socket, down to 12 times `height`), then sockets along the piece's own axis.
   Each step must create the full triangle strip on every rim edge. The builder discards incomplete steps, rolls back all their geometry and records them in `degenerate_steps`.

6. **Rest pose.** The first step that keeps the closure out of sight in the rest pose is used, so
   the model looks the same standing still. Rays decide first: from four points of every closure
   triangle in 42 directions, a closure is wrong where nothing of the body is in front of it and
   the skin of its own piece or of a seam neighbour is behind it. One stray pair in a thousand
   passes. Then pixels decide: the closure is drawn against the depth of the unchanged model in
   twelve views (`REST_VIEWS`, 240 by 300 pixels) and may cover at most `letPass` (2) pixels of
   body, summed over the views. A closure that covers more is moved one step on and the model is
   built again; the report's `passes` count the builds. Covering the room where the unchanged
   model showed the room is what a closure is for and is never counted.
7. **Limits.** A closure that would take its mesh past the engine's limits
   ([budget audit](audits/budget.md)) goes to a piece that rides with it instead: one that keeps
   its rest-pose relation to it in every KEY given and has room, such as the overflow piece of a
   full torso. That piece gets its own copy of the rim's vertices and of the texture vertices the
   closure uses; the full mesh is not touched. No node is added and no KEY changes. With no such
   piece, or with no KEYs given, the closure is left. A mesh's radius is raised when a closure
   vertex lies outside it.

## Read the report

| Field | Meaning |
| --- | --- |
| `status` | `closed`: closures were made and none was left open. `partly_closed`: some were left. `unchanged`: none was made. |
| `seams` | Every two pieces that share open edges: their `nodes`, `names`, `shared_edges`, and why the seam was `skipped` when it was. |
| `closures` | One row per rim run of a piece: `node`, `mesh`, `neighbours`, `closed_loop`, `edges` and `steps_tried` (step, wrong ray pairs, pairs tested). A closure that was made adds `shape`, `height_in_rim_radii`, `faces_added`, `vertices_added`, `texture_vertices_added`, `first_face` (its faces are the mesh's faces from there on) and `rest_pixels`. When another piece carries it, `carried_by` names that piece and `mesh` is that piece's mesh. One that was not made gives the reason in `left_open`. |
| `passes` | One row per build: closures made, and how many the pixel test moved on. |
| `largest_mesh` | The largest vertex, texture-vertex and face counts of a mesh after the edit. |
| `shared_meshes` | Meshes several nodes carry. They are drawn and never closed. |

The usual reasons a closure is left open:

| `left_open` | What to do |
| --- | --- |
| fewer than 3 edges in this run | Nothing, usually: two pieces touch along a sliver. |
| would take the mesh over a limit | Give the puppet's KEYs, so that the pieces that ride with it are known. If the report then says no piece that rides with it has room, split the piece (an overflow node, see [mesh limits](companion-models.md#mesh-limits)) and close again. A new node raises the node count, so pad the KEYs the puppet plays to `JOINTS 64` (`padKeyFilesJoints64`) as that section says. |
| every step left to try shows over the skin in the rest pose | The rim is far from flat, or the source had two shells there (a boot under a trouser leg). Model that joint by hand. |
| rim edges without a textured face | The rim's faces carry no texture vertices. |
| the run passes one place twice | Two openings touch at a point. Separate them in the source. |

## Check the result

- `auditBudget(closed)` for the mesh limits, as for any edited model.
- Compare the rest pose with the unchanged model from several sides. The pixel test lets up to two
  pixels pass per closure; `rest_pixels` says how many each closure used.
- Look at the far-bent poses that showed the room: the walk, the crouch, a jump. This is the check
  that counts, in the game, in each edition you ship.
- `auditArticulation` before and after tells you whether the gap between the pieces changed. See
  the first limit below before reading its count as a verdict on the closures.

## Parameters

| Parameter | Default | Meaning |
| --- | --- | --- |
| `keys` | none | The KEYs the model's puppet plays, as a list or the dictionary `loadKeyFolder` returns. With none, every seam is closed and no closure is carried. |
| `geoset` | 0 | The detail level to close. |
| `height` | 0.12 | First closure height, in mean rim radii. On Red's Trandoshan mercenary (three-row domes on the knee rings, 2026-12-07) 0.12 changed no rest-pose pixel; 0.25 and 0.6 showed through the thigh. |
| `rows` | 1 | Rows per closure. 1 is a fan and adds one vertex and no texture vertex. 3 is a rounder dome that adds two rows of vertices and four texture vertices per rim edge. |
| `minEdges` | 3 | Fewest shared edges that make a seam, and fewest edges in a run that is closed. Coda's number. |
| `weld` | 0.00002 | Rim vertices of two pieces this close in the rest pose are one place. |
| `target` | `JKDF2` | Whose mesh limits apply. `IJIM` and `GRIM` have none sourced, so nothing is left for a limit there. |
| `views`, `viewSize`, `letPass` | `REST_VIEWS`, (240, 300), 2 | The rest-pose pixel test. Azimuth and elevation as `cameraDirection` reads them. |
| `viewCentre` | middle of the body | The horizontal point the views turn about. |

## Measured

Red's research script (`RED-knee_caps.py --joints=seams`, 2026-12-14) closed two cohorts of
players built by Coda's converters, with one-row fans at 0.12 radii. It read every stock KEY, 504
names, with each player's own replacing those of the same name.

| Cohort | Bodies | Closures made | Left open | Faces added |
| --- | ---: | ---: | ---: | ---: |
| Battlefront II players | 48 | 1,466 | 219 | 15,572 |
| Empire at War players that ring caps had not made whole | 21 | 650 | 190 | 6,103 |

Left open on the first cohort: 112 runs under three edges, 52 with no step out of sight, 55 at a mesh
limit. On the second: 75, 57 and 58.

Judged again by the 62 KEYs the player's puppet plays, 177 of those closures (795 faces, on 16 of
the 69 bodies) sit on seams between a full piece and its overflow piece, which never open, and 77
of the 113 left at a mesh limit were on such seams. 36 were on joints.

By Coda's measure a body comes apart when a connected region of 150 pixels or more, other than the
largest, is on screen (walk, crouch and jump, front and rear, every second frame, back faces culled,
360 by 450). 31 of the 48 came apart before and 29 of those 31 were whole after. 13 of the 21 were
whole after. The rest pose was identical in four views on 31 of the 48 and on 14 of the 21. Elsewhere
it differed by 1 to 7 pixels, or by up to 66 where the closures closed room that the unchanged body
showed standing still. No room pixel opened on any body. OpenJKDF2 loaded and drew all 140 runs, both
editions of every candidate beside its parent. Retail was not run. `auditArticulation` on walk, crouch and jump
went from 11,094 daylight findings to 661 on the first cohort and from 5,390 to 1,526 on the second,
with no body worse.

This module as first committed (`ebf44ee`) was then run on the same 69 bodies, with the script's KEYs
and with `viewCentre` at the model's origin as in the script, and compared with the script's:

- 54 bodies came out the same, face for face.
- 6 differ in one closure, or two, that covers two or three pixels of body in the rest pose and
  settled at another step. The two tools' rest poses differ by about 0.00000002 JK units, which is
  enough to carry a pixel across the threshold.
- 9 differ where a mesh is full and the order decides which closures still fit. The module closes
  a piece's longest runs first. The script closed them in the order it met them.
- On all 15 the detached-region sweep gives the script's verdicts: 13 whole, the two mounted Night
  Sisters not. Both rest poses differ from the unchanged body by 0 to 2 pixels. No room pixel
  opened. Room pixels closed over the sampled walk are within 1% of the script's on 8 bodies, 4%
  fewer on one, 15% fewer on the four Wookiees and 20% more on the two Night Sisters.

Longest first is a rule, not a proof. At a full mesh no order is right for every body. Split the
piece.

That run's totals: 1,454 closures and 231 left open on the first cohort, 628 and 212 on the second.

With carried closures and the puppet's KEYs (`2ab9b84`), the 16 bodies above were closed again from
their parents:

| | Script | This module |
| --- | ---: | ---: |
| Closures made | 652 | 492, 20 of them carried |
| Of those, on seams that never open | 177 | 0 |
| Faces added | 5,788 | 5,361 |
| Left open at a mesh limit, on joints | 36 | 6 |
| Left open, all reasons | 225 | 79 |

The 6 are on one torso that is full and has nothing riding with it. Closing them takes an overflow node on
that torso and the package's 358 KEYs padded to `JOINTS 64`, as the report table above says; that was not
built. The detached-region sweep gives
every one of the 16 the verdict it gave the script's body. The rest pose is identical to the
unchanged body on 11 and differs by 2 or 3 pixels on 5, and no room pixel opened. Room pixels closed
over the sampled walk rise by half on two bodies whose neck ring is now closed, by 11% on one whose
waist is, by 2.5% on four, and stay within 2% on the other nine. OpenJKDF2 loaded and drew all 32
runs.

The records are in Red's deliveries of 2026-12-14, not in this repository.

## Limits

- **The notch stays.** The closures close each piece's end. They do not fill the gap that opens
  between the two closed ends on the outside of a far bend. There the joint shows surface on both
  sides of the gap instead of the room, and the gap is still a gap: on a tube bent 90 degrees at
  its rim `auditArticulation` counts as many lines after as before
  (`tests/core/test_seam_closures.py`). Filling the notch takes overlap between the pieces or a
  joint piece of its own, which is a modelling decision.
- Only one geoset changes. A model with several detail levels needs the call for each.
- A mesh that several nodes carry is drawn in the tests and never closed.
- Every face is taken as opaque. A body whose texture has cut-out texels is judged as if they were
  solid.
- The rest-pose tests look at the rest pose. A closure may show in a motion that folds a piece into
  its neighbour.
- Each closure is judged on its own. One that stands behind another is still counted.
- The pixel test is a threshold on a 240 by 300 drawing. A closure that covers two or three pixels
  can settle one step earlier or later when the model is posed with different rounding.
- Pieces are whole meshes. A character whose joint lies inside one mesh has no seam there.
