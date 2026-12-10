# SPDX-License-Identifier: GPL-3.0-or-later
"""Adjust selected KEY tracks against native body geometry, based on Red's arm solve."""
from copy import deepcopy
from dataclasses import dataclass

import numpy as np

from ..audit.bodyclearance import penetration
from ..audit.pose import PoseLayer, blendLocalPose, jointFrames, keyTrack, sampleTrack
from ..types import Vector3f
from .keyMotion import _indices, _times


@dataclass(frozen=True)
class Grip:
    """Preserve a point on one hand in its partner joint's frame and optionally its orientation."""
    hand: int
    partner: int
    point: tuple = (0., 0., 0.)
    weight: float = 1.
    orientationWeight: float = 0.  # JK units per unit of rotation-matrix difference


def _gripValues(frames, grip):
    a, b = frames[grip.hand], frames[grip.partner]
    position = b[:3, :3].T @ (a[:3, :3] @ grip.point + a[:3, 3] - b[:3, 3])
    rotation = b[:3, :3].T @ a[:3, :3]
    return np.r_[grip.weight*position, grip.orientationWeight*rotation.ravel()]


def _bakeCorrection(track, times, corrections, translation):
    """Superimpose piecewise-linear corrections on *source* holds, velocities, jumps and spins."""
    original = deepcopy(track)
    boundaries = sorted(set(times) | {float(e.frame) for e in original.keyframes})
    if any(b.frame <= a.frame for a, b in zip(original.keyframes, original.keyframes[1:])):
        raise ValueError('arm solve requires strictly increasing entries on edited tracks')
    result = []
    for i, time in enumerate(boundaries):
        source = original.keyframes[0]
        for e in original.keyframes:
            if e.frame > time:
                break
            source = e
        entry = deepcopy(source)
        entry.frame = time
        pos, rot = sampleTrack(original, time)
        offset = np.array([np.interp(time, times, values) for values in corrections.T])
        slope = np.zeros(3)
        if i+1 < len(boundaries):
            nextTime = boundaries[i+1]
            nextOffset = np.array([np.interp(nextTime, times, values) for values in corrections.T])
            slope = (nextOffset-offset)/(nextTime-time)
        bit = 1 if translation else 2
        old = np.asarray(source.deltaPosition if translation else source.deltaRotation)
        velocity = (old if int(source.flags) & bit else np.zeros(3)) + slope
        entry.position = Vector3f(*(pos+offset if translation else pos))
        entry.orientation = Vector3f(*(rot if translation else rot+offset))
        if translation:
            entry.deltaPosition = Vector3f(*velocity)
        else:
            entry.deltaRotation = Vector3f(*velocity)
        entry.flags = (int(source.flags) & ~bit) | (bit if np.any(velocity) else 0)
        result.append(entry)
    track.keyframes = result


def solveArmClearance(geometry, key, frames, *, joints, pairs, translations=(), grips=(),
                      background=None, lockedFrames=(), margin=0., maxDegrees=30.,
                      maxTranslation=.01, regularization=.00002, continuity=.00002,
                      maxEvaluations=40, priority=10, additionalBodies=(), seeds=()):
    """Bake corrections on controlled joints; return (new native KEY, per-frame measurements).

    Each test pose plays the source KEY over background(frame), a list of PoseLayers. A grip
    constrains the relative transform the source actually had at that frame. As in Red's
    one-/two-hand profiles the caller chooses explicitly which directions of overlap to penalize.
    Distances use JK units, rotation parameters degrees. Regularization and continuity cost in
    JK units per degree (translation scaled by maxDegrees/maxTranslation). Solve bounds apply
    to corrections, never absolute animation angles. Unreachable goals remain in the report.
    """
    try:
        from scipy.optimize import least_squares
    except ImportError as exc:
        raise ImportError('The arm solver needs scipy in the Python running the solve') from exc
    times = _times(frames)
    if tuple(sorted(set(times))) != times or times[0] < 0 or times[-1] > key.numFrames:
        raise ValueError('solve frames must be increasing within the clip')
    joints = tuple(_indices(geometry.model, joints))
    translations = tuple(_indices(geometry.model, translations))
    controls = [(j, False) for j in joints] + [(j, True) for j in translations]
    if not controls or any(keyTrack(key, j) is None for j, _ in controls):
        raise ValueError('every controlled joint requires an effective source track')
    pairs = geometry.pairs(pairs)
    if not pairs:
        raise ValueError('at least one directed body pair is required')
    parts = {part for pair in pairs for part in pair}
    bodies = (geometry, *additionalBodies)
    for other in bodies[1:]:
        other.pairs(pairs)
        for j, _ in controls:
            _indices(other.model, [j])
            if other.model.meshHierarchy[j].name.casefold() != geometry.model.meshHierarchy[j].name.casefold():
                raise ValueError(f'joint {j} differs between controlled skeletons')
    locations = [(getattr(body.model, 'name', str(i)), pair, len(body.probes[pair[0]][0]))
                 for i, body in enumerate(bodies) for pair in pairs]
    locked = set(lockedFrames)
    if not locked.issubset(times):
        raise ValueError('locked frames must occur in solve frames')
    if (not np.isfinite([maxDegrees, maxTranslation, regularization, continuity, margin]).all()
            or min(maxDegrees, maxTranslation) <= 0 or min(regularization, continuity, margin) < 0
            or not isinstance(maxEvaluations, int) or maxEvaluations < 1):
        raise ValueError('invalid solver bounds, weights or evaluation count')
    grips = tuple(grips)
    for grip in grips:
        for body in bodies:
            _indices(body.model, [grip.hand, grip.partner])
        if (np.shape(grip.point) != (3,) or not np.isfinite(grip.point).all()
                or not np.isfinite([grip.weight, grip.orientationWeight]).all()
                or min(grip.weight, grip.orientationWeight) < 0):
            raise ValueError('invalid grip point or weight')
    limits = np.repeat([maxTranslation if trans else maxDegrees for _, trans in controls], 3)
    scale = maxDegrees / limits
    prior = np.zeros(len(limits))
    zero = prior.copy()
    seeds = [np.asarray(seed, dtype=float).reshape(-1) for seed in seeds]
    if any(seed.shape != zero.shape or not np.isfinite(seed).all() or (abs(seed) > limits).any()
           for seed in seeds):
        raise ValueError('each seed needs one bounded 3-vector per control (rotations, then translations)')
    corrections, reports = [], []
    for t in times:
        layers = list(background(t)) if background else []
        layer = PoseLayer.playKey(key, t, priority)
        scenes = []
        for body in bodies:
            local = blendLocalPose(body.model, layers+[layer])
            # Applying corrections directly to the posed PYRs is valid only if this source
            # drives the joint alone at full weight.
            if any(local.drivenBy[j] != (len(layers),) for j, _ in controls):
                raise ValueError(f'background competes with the controlled track at frame {t}')
            starts = (local.rotations.copy(), local.positions.copy())
            originalFrames = jointFrames(body.model, local)
            targets = [_gripValues(originalFrames, grip) for grip in grips]
            scenes.append((body, local, starts, targets))
        def evaluate(x):
            depths, residuals = [], []
            for body, local, starts, targets in scenes:
                for (j, trans), amount in zip(controls, x.reshape(-1, 3)):
                    array = local.positions if trans else local.rotations
                    array[j] = starts[int(trans)][j] + amount
                world = jointFrames(body.model, local)
                scene = body.world(world, parts)
                depths.extend(penetration(scene[a][1], scene[b][0], margin=margin) for a, b in pairs)
                residuals.extend(_gripValues(world, grip)-target for grip, target in zip(grips, targets))
            depths = np.concatenate(depths)
            residuals.append(depths)
            residuals.extend((regularization*scale*x, continuity*scale*(x-prior)))
            return np.concatenate(residuals), depths
        original, before = evaluate(zero)
        chosen = zero
        evaluations = 0
        if t not in locked and (before.any() or np.any(prior)):
            bestCost = np.dot(original, original)
            for seed in (prior, *seeds):
                fit = least_squares(lambda x: evaluate(x)[0], seed, bounds=(-limits, limits),
                                    x_scale=limits, max_nfev=maxEvaluations, gtol=1e-12)
                evaluations += fit.nfev
                cost = np.dot(fit.fun, fit.fun)
                if cost < bestCost:
                    chosen, bestCost = fit.x, cost
        _, after = evaluate(chosen)
        worst = int(np.argmax(after))
        for bodyName, pair, count in locations:
            if worst < count:
                break
            worst -= count
        reports.append(dict(frame=t, before=float(before.max()), after=float(after.max()),
                            worstPair=pair, body=bodyName, locked=t in locked, evaluations=evaluations))
        prior = chosen.copy()
        corrections.append(prior.reshape(-1, 3))
    # Outside the requested window corrections fade back to the untouched clip at the adjacent
    # authored/integer sample. A single solved frame therefore does not offset the whole clip.
    data = list(corrections)
    bakeTimes = list(times)
    if times[0] > 0:
        bakeTimes.insert(0, max(0., times[0]-1.))
        data.insert(0, np.zeros_like(corrections[0]))
    if times[-1] < key.numFrames:
        bakeTimes.append(min(float(key.numFrames), times[-1]+1.))
        data.append(np.zeros_like(corrections[-1]))
    result = deepcopy(key)
    data = np.asarray(data)
    for index, (joint, translation) in enumerate(controls):
        if np.any(data[:, index]):
            _bakeCorrection(keyTrack(result, joint), bakeTimes, data[:, index], translation)
    return result, reports
