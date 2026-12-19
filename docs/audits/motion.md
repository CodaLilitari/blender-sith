# Check and author JK and MotS character motion

Red traced a spinning arm to the way JK blends two KEY rotations. Two sets of pitch, yaw and roll values can describe the same wrist orientation. When the engine averages their offsets from the model's rest pose, the wrist can turn through a large angle between two identical-looking endpoint poses. A second problem showed up when a moving forearm, held prop and lower-body stepping track played together. Looking at the stroke alone hid which pieces overlapped in play.

These five operations work with native 3DO and KEY files. Red developed the checks and authoring methods while animating a held prop across multiple character rigs. This implementation accepts a project’s own models, KEYs, attachment geometry and transition windows.

| Job | Question or output |
| --- | --- |
| `whirl` | Which joint takes a detour during a selected crossfade or within a KEY entry? |
| `rebranch` | Can equivalent Euler values improve a crossfade while preserving the source motion? |
| `bridge` | Generate a one-shot KEY between a chosen frame in each of two clips. |
| `body` | How much of one rigid part enters another, at which frame, and how does that compare with standing? |
| `arms` | Generate a candidate KEY that reduces selected arm or attachment overlaps under specified grip and pose constraints. |

## Run a job

With this source tree on the Python path, run `python -m sith.motion job.json`. Results are JSON on standard output. For the three jobs that write animations, add `--output new-candidate.key`. The destination must be a new filename in an existing directory. Paths inside the JSON resolve from its directory. NumPy supports the audits, bridge and rebranch operations. The arm solver also uses SciPy's bounded least-squares optimizer.

For a minimal whole-body job, save `{"operation":"body","model":"actor.3do","keys":{},"frames":[0]}` beside the model. That measures its rest pose. To test an animation, supply its KEY and a moving layer as below. A report with `status: measured` records observations without declaring the motion acceptable.

## Use the result in CI

Add a `limits` object to declare what counts as failure in your project. For example, `"limits": {"shareAboveStand": 0.03, "depthAboveStand": 0.001}` flags a directed pair when its observed overlap exceeds the stand by three percentage points or its deepest sample exceeds the standing depth by 0.001 JK units. The limits apply to every selected pair. Omit intentional grip contacts from that selection.

| Job | Available limits |
| --- | --- |
| `body` | `shareAboveStand`, `depthAboveStand`, `footBelowStand` |
| `whirl`, `rebranch`, `bridge` | `crossfadeDegrees`, `withinDegrees`, `jumpDegrees` |
| `arms` | `remainingDepth` (includes the requested clearance margin) |

Run `python -m sith.motion job.json > motion-report.json`. Exit 0 records a measured result or that all supplied limits passed. Exit 1 sets `status` to `over_limits` and lists each finding with its limit, observation and location, or to `insufficient_coverage` when the job collected no observations for a requested limit. Authoring jobs still save the candidate for inspection. Exit 2 reports invalid job data or an I/O failure as a JSON error on standard error. Run `python tests/run.py --suite core` from the source tree for regression coverage; install SciPy to include the optimizer cases.

Body rows contain the model's rest baseline, the selected stand baseline, and the observed extrema. Set `timelineFps` to record seconds beside body frames. Without it the body audit leaves those seconds null. Whirl rows take each KEY's own FPS, and the arm solve uses the edited clip's FPS by default. An arm failure names the worst body and directed pair; a transition failure gives both participating frame numbers.

### Find a spinning joint

```json
{
  "operation": "whirl",
  "model": "actor.3do",
  "keys": {"ready": "ready.key", "swing": "swing.key"},
  "outgoing": "ready",
  "incoming": "swing",
  "outgoingFrames": [0, 5, 10],
  "incomingFrames": [0, 1, 2],
  "joints": [5, 6, 7]
}
```

Choose frames from the transition the COG or puppet actually plays. The crossfade checks every combination of the listed outgoing and incoming frames. For each joint it returns the largest angular difference in degrees from the shortest quaternion path, plus the two frames involved. The default blend weights are 25%, 50% and 75%. Each missing track contributes the model's rest pose. This check models a complementary two-track crossfade at equal effective priority. For other priority or weight schedules use the native layered pose API.

The `within` rows follow each entry's own velocity flags. `degrees` measures its departure from a shortest rotation, and `jumpDegrees` measures the physical discontinuity at the next entry. A deliberate full turn can legitimately have a large detour. A turn through exactly 180° has two equally short choices. Inspect the reported frame against the intended animation.

For a repair, change the job to `"operation": "rebranch"`, select the clip with `"key": "swing"`, and supply `"anchors": [{"frame": 0, "partner": "ready", "partnerFrame": 5}]`. Multiple anchors may cover entry and exit fades, including different stance frames. The rebranch chooses between equivalent Euler forms using the worst sampled anchor error on each entry. It transforms the pitch velocity with the alternate form so holds, fractional entries, intentional spins, positions and markers retain their original timing. Repeat the whirl check on every target character because their rest rotations can differ.

To generate a transition clip, use `"operation": "bridge"` and the same `outgoing` and `incoming` clips. Supply scalar `outgoingFrame`, `incomingFrame`, an integer `frames` of at least two, and `fps`. The bridge samples eased shortest rotations and interpolates positions from the first pose through the last. It adds no gameplay markers. The optional `joints` list limits track ownership. By default it writes the union of the two effective clips' tracks on the model. Inspect the engine's component interpolation between samples, especially near a pitch of ±90°.

### Measure overlap during layered playback

```json
{
  "operation": "body",
  "model": "actor.3do",
  "keys": {"stand": "stand.key", "plant": "step.key", "stroke": "swing.key"},
  "frames": [0, 2, 4, 6, 8],
  "baseline": [{"key": "stand"}],
  "layers": [
    {"key": "stand"},
    {"key": "plant", "priority": 1, "rate": 0.5},
    {"key": "stroke", "priority": 2, "rate": 1}
  ],
  "attachments": [{"name": "prop", "joint": 12, "model": "prop.3do"}],
  "pairs": [["prop", 17], [12, 5], [5, 11], [11, 5]],
  "feet": [4, 10],
  "samples": 160
}
```

Joint indices above illustrate a Kyle-compatible hierarchy. Inspect the actual model before choosing indices. `groups` accepts the joint names or indices that own rigid parts; it defaults to the fork's Kyle groups when available, or each individual node. Unlisted descendants are included with their owner and retain their actual transforms. `attachments` mounts another static 3DO, including its hierarchy and pivots, in the specified joint frame. The mesh source uses the selected model geoset (default 0).

For each layer, source frame = `frame + rate * timeline frame`. Both parameters default to zero, holding a stand at its first frame. To play a second clip at the same speed in seconds, use its FPS divided by the timeline FPS as its rate. Source frames clamp to the last authored integer frame unless `clamp` is false. Priority uses the COG PlayKey low priority and its high priority two above. `weight` defaults to 1.

Pairs are directional. Omit `pairs` to test every part against every other. Each pair reports the standing and worst observed share (0–1), penetration depth in JK units, and separate frames for peak share and depth. `feet` uses actual polygon vertices and reports the lowest displacement from the lowest baseline foot. `probeRanges` can restrict a source limb’s samples, e.g. `[[13, 11, 0.4, 1.2]]` keeps points between 40% and 120% along the shoulder-to-elbow axis in the rest pose while retaining the full target volume.

The test samples surfaces deterministically in proportion to triangle area. Inside is the absolute generalized winding number above one half. Depth is the nearest triangle distance. Open shells, inconsistent winding, overlapping components, narrow features and small contact patches affect the measurement. Increase `samples` and sample additional frames around a finding. Red’s original scripts use voxel fields and a different sampling scheme, so their percentages and depths can differ.

### Correct arm clearance

Use `"operation": "arms"` in the body job with the stroke in `"key"`. List the supporting stand and plant in `layers`; the solver adds the stroke on top. Supply `joints` for allowed rotations and optional `translations` for joints allowed to slide. Each controlled joint must have a track in the source KEY. `pairs` defines the surfaces whose penetration to penalize.

For a one-handed swing, choose directed hand/prop-against-body and opposing-arm pairs. For a two-handed grip, omit intended hand contact and use a relation such as `"grips": [{"hand": 6, "partner": 12, "point": [0, 0, 0], "weight": 2, "orientationWeight": 0.01}]`. This keeps the selected hand point near its authored location in the other joint's frame and optionally preserves the authored relative orientation. A grip is a weighted constraint. Use `lockedFrames` to preserve an opening or recovery pose exactly. List each locked frame in `frames`.

`additionalModels` accepts compatible rigs that must share the same generated KEY. Each model receives its own pose and grip targets. The optimizer considers all models' collision depths. `settings` accepts `maxDegrees`, `maxTranslation` (JK units), `margin` (JK units), `regularization`, `continuity`, `maxEvaluations` and the active KEY's `priority`. For a deeply embedded arm, supply one or more alternate `seeds`: each seed lists one pitch/yaw/roll correction per rotational control, followed by one xyz offset per translation control. Every seed must lie within the configured bounds.

The solver reports the largest sampled penalty before and after at each requested frame. It can leave residual intersections, particularly when several goals conflict. Positions between solved times use interpolated corrections on top of the original velocities. Re-run the whole-body check on the saved candidate with extra samples and intermediate frames, then check the actual animation in game. The two audits use different angles to answer different questions: a clear body pose can still spin during a fade.

## Python entry points

The matching source revision of the MCP companion advertises `audit_motion` in its tool list. Supply an allowlisted absolute `model_path`, an absolute `key_dir`, and an explicit `keys` list of up to 16 plain filenames. Put the `body` or `whirl` operation and its parameters inside `settings`; refer to the KEYs there by filename. For a rest pose use `keys: []` and omit `key_dir`. An optional top-level `attachments` list accepts up to eight objects with `name`, a joint index and allowlisted `model_path`.

For example, a `settings` object of `{"operation":"whirl","outgoing":"stand.key","incoming":"swing.key","outgoingFrames":[0,5],"incomingFrames":[0,1],"limits":{"crossfadeDegrees":20}}` tests four reachable frame pairs. The bounded worker admits up to 256 timeline samples, 4,096 crossfade frame combinations, 16,384 entries across the two KEYs and 128 directed body pairs. Group and joint selectors are numeric indices. Each result includes the full report path, snapshot receipts, a bounded findings list and total counts. Look for the threshold or coverage outcome under `audit.motion.status`.

- `sith.key.keyMotion.auditTransition` and `auditInterpolation` return measurements.
- `sith.key.keyMotion.rebranchKey` and `makeBridge` return new native KEY resources.
- `sith.audit.bodyclearance.BodyGeometry` and `auditBody` accept models, optional attachments and an iterable of frame labels and native `PoseLayer` sets.
- `sith.key.armClearance.solveArmClearance` returns a new KEY and per-frame measurements. The CLI writes the KEY through the native writer and refuses an existing destination.
