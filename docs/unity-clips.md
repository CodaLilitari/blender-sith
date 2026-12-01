# Unity clips

`sith.key.unityClip` reads Unity's compressed (Mecanim, non-legacy) generic clips without Unity or Blender. It takes
the plain numbers of a clip's `m_MuscleClip.m_Clip` and `m_ClipBindingConstant`; loading the objects (UnityPy, for
example) is the caller's job.

| Step | Call |
| --- | --- |
| Streamed frames from `m_StreamedClip.data` | `streamedFrames(words)` |
| All curves of a clip, evaluated at any time | `ClipCurves(streamedWords, streamedCount, denseSamples, denseCurveCount, denseRate, denseBegin, constants).evaluate(curve, times)` |
| Which curves each binding takes | `bindingLayout([(pathHash, attribute, typeID), ...])` |
| A transform path's binding hash | `pathHash('pelvicJNT/spine1JNT')` (CRC-32) |
| Position, rotation and scale tracks by transform path | `sampleTransformChannels(curves, bindings, paths, times)` |

## What to check on a new game

- **Curve count:** the bindings' curve count must equal the clip's streamed + dense + constant count. `sampleTransformChannels` refuses a
  clip where they differ.
- **Binding base:** build the path table from the object the hashes resolve against. That is not always the
  Animator's: Galaxy of Heroes binds below the Animator's `Scaler` child. Pick the transform whose descendants
  resolve the most hashes.
- **Constant positions:** most clips never move a bone's offset, so a correct mapping puts nearly every constant
  position on the rest position.
- **Loops:** a cycle's first and last frames should match.
- **Rotations:** normalise them, and sample at the clip's own rate. A joint that snaps half a turn between two dense
  rows passes near zero length in between, and JK will interpolate that turn over one frame.

The Galaxy of Heroes Droideka (Red, 2026-11-30) is the worked example in [companion models](companion-models.md).
