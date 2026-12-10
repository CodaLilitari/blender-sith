# SPDX-License-Identifier: GPL-3.0-or-later
"""Author and audit native KEY transitions. Adapted from Red's motion tools."""
from copy import deepcopy
from dataclasses import dataclass
import math

import numpy as np

from .key import Key, KeyFlag, KeyNode, Keyframe
from .keyEuler import eulerTwin, nearestEuler, unwrapEuler
from ..audit.pose import keyTrack, normalizeAngleAcute, sampleTrack
from ..types import Vector3f


def _quaternion(pyr):
    """Unit quaternion (w,x,y,z) of Rz(yaw) Rx(pitch) Ry(roll)."""
    half = np.radians(pyr) / 2
    p, y, r = np.moveaxis(np.sin(half), -1, 0)
    a, b, c = np.moveaxis(np.cos(half), -1, 0)
    return np.stack((a*b*c-p*y*r, p*b*c-a*y*r, a*b*r+p*y*c, a*y*c+p*b*r), axis=-1)


def _slerp(a, b, u):
    dot = np.sum(a*b, axis=-1, keepdims=True)
    b = np.where(dot < 0, -b, b)
    theta = np.arccos(np.clip(abs(dot), 0, 1))
    # sinc(t/pi) = sin(t)/t, including the limit at zero.
    q = ((1-u)*np.sinc((1-u)*theta/np.pi)*a + u*np.sinc(u*theta/np.pi)*b)
    return q / np.linalg.norm(q, axis=-1, keepdims=True)


def _pyr(q):
    w, x, y, z = q
    sinPitch = np.clip(2*(y*z+w*x), -1, 1)
    pitch = math.asin(sinPitch)
    if abs(sinPitch) < 1-1e-14:
        yaw = math.atan2(2*(w*z-x*y), 1-2*(x*x+z*z))
        roll = math.atan2(2*(w*y-x*z), 1-2*(x*x+y*y))
    else:
        yaw = math.atan2(2*(x*y+w*z), 1-2*(y*y+z*z))
        roll = 0
    return np.degrees((pitch, yaw, roll))


def _weights(weights):
    weights = tuple(map(float, weights))
    if not weights or any(not 0 <= u <= 1 for u in weights):
        raise ValueError('provide at least one finite weight between zero and one')
    return weights


def rotationDetour(a, b, rest=None, weights=(.25, .5, .75)):
    """Worst difference in degrees from shortest rotation, on one or many pairs of PYRs.

    With a rest PYR, reproduce an equal-priority two-KEY crossfade with complementary
    weights. Without one, reproduce the component interpolation within a KEY entry.
    """
    a, b = np.broadcast_arrays(np.asarray(a, dtype=float), np.asarray(b, dtype=float))
    qa, qb = _quaternion(a), _quaternion(b)
    if rest is not None:
        a, b = normalizeAngleAcute(a-rest), normalizeAngleAcute(b-rest)
    worst = np.zeros(a.shape[:-1])
    for u in _weights(weights):
        actual = (1-u)*a + u*b
        if rest is not None:
            actual = rest + normalizeAngleAcute(actual)
        ideal = _slerp(qa, qb, u)
        dot = np.sum(_quaternion(actual)*ideal, axis=-1)
        worst = np.maximum(worst, np.degrees(2*np.arccos(np.clip(abs(dot), 0, 1))))
    return worst


def _indices(model, joints):
    if joints is None:
        return range(len(model.meshHierarchy))
    indices = list(dict.fromkeys(joints))
    if any(not isinstance(j, int) or not 0 <= j < len(model.meshHierarchy) for j in indices):
        raise ValueError('joint index outside the model hierarchy')
    return indices


def _times(frames):
    frames = tuple(map(float, frames))
    if not frames or not np.isfinite(frames).all():
        raise ValueError('provide at least one finite frame')
    return frames


def _values(model, key, joint, frame):
    track = keyTrack(key, joint)
    if track:
        return sampleTrack(track, frame)
    node = model.meshHierarchy[joint]
    return np.array(node.position), np.array(node.rotation)


def auditTransition(model, outgoing, incoming, outgoingFrames, incomingFrames, *, joints=None,
                    weights=(.25, .5, .75)):
    """Worst crossfade per joint over every requested pair of outgoing and incoming frames."""
    outgoingFrames, incomingFrames = _times(outgoingFrames), _times(incomingFrames)
    weights = _weights(weights)
    rows = []
    for j in _indices(model, joints):
        if keyTrack(outgoing, j) is None and keyTrack(incoming, j) is None:
            continue
        a = np.array([_values(model, outgoing, j, f)[1] for f in outgoingFrames])
        b = np.array([_values(model, incoming, j, f)[1] for f in incomingFrames])
        rest = np.asarray(model.meshHierarchy[j].rotation)
        best = (-1., None, None)
        # One outgoing frame at a time bounds work space for long loops.
        for frame, rotation in zip(outgoingFrames, a):
            scores = rotationDetour(rotation, b, rest, weights)
            idx = scores.argmax()
            if scores[idx] > best[0]:
                best = float(scores[idx]), frame, incomingFrames[idx]
        rows.append(dict(joint=j, degrees=best[0], outgoingFrame=best[1], incomingFrame=best[2],
                         outgoingSeconds=best[1]/outgoing.fps if outgoing.fps > 0 else None,
                         incomingSeconds=best[2]/incoming.fps if incoming.fps > 0 else None))
    return rows


def auditInterpolation(model, key, *, joints=None, weights=(.25, .5, .75)):
    """Report per-entry detours (including authored spins) and unblended jumps at the next entry."""
    weights = _weights(weights)
    rows = []
    for j in _indices(model, joints):
        track = keyTrack(key, j)
        if track is None:
            continue
        entries = track.keyframes
        for i, e in enumerate(entries):
            nextEntry = entries[i+1] if i+1 < len(entries) else None
            end = float(nextEntry.frame) if nextEntry else float(key.numFrames)
            if end <= e.frame:
                continue
            a = np.asarray(e.orientation)
            b = a + (np.asarray(e.deltaRotation)*(end-e.frame) if int(e.flags) & 2 else 0)
            jump = 0.
            if nextEntry:
                dot = abs(np.dot(_quaternion(b), _quaternion(nextEntry.orientation)))
                jump = math.degrees(2*math.acos(min(1., dot)))
            rows.append(dict(joint=j, frame=float(e.frame), end=end,
                             seconds=e.frame/key.fps if key.fps > 0 else None,
                             endSeconds=end/key.fps if key.fps > 0 else None,
                             degrees=float(rotationDetour(a, b, weights=weights)), jumpDegrees=jump))
    return rows


@dataclass(frozen=True)
class BlendAnchor:
    """At frame of the edited clip, match the native crossfade with partner at partnerFrame."""
    frame: float
    partner: object
    partnerFrame: float


def rebranchKey(model, key, anchors, *, joints=None):
    """Choose equivalent Euler forms at specified crossfades, leaving each segment's path intact.

    Uses the maximum error at anchors in each entry. Ties favor continuity with the preceding
    entry and then the originally authored form. The incoming segment's actual flagged
    velocity provides the reference at a boundary, including for deliberate full turns.
    """
    anchors = tuple(anchors)
    for anchor in anchors:
        _times((anchor.frame, anchor.partnerFrame))
    result = deepcopy(key)
    for j in _indices(model, joints):
        track = keyTrack(result, j)
        if not track:
            continue
        rest = np.asarray(model.meshHierarchy[j].rotation)
        entries = track.keyframes
        groups = [[] for _ in entries]
        for anchor in anchors:
            index = max((i for i, e in enumerate(entries) if e.frame <= anchor.frame), default=0)
            original = sampleTrack(track, anchor.frame)[1]
            partner = _values(model, anchor.partner, j, anchor.partnerFrame)[1]
            groups[index].append((original, partner))
        previousEnd = None
        for i, e in enumerate(entries):
            original = np.asarray(e.orientation)
            start = original if previousEnd is None else previousEnd
            options = []
            for alternate in (False, True):
                raw = eulerTwin(original) if alternate else original
                value = np.asarray(unwrapEuler(start, raw))
                error = max((float(rotationDetour(eulerTwin(a) if alternate else a, b, rest))
                             for a, b in groups[i]), default=0.)
                options.append((round(error, 5), np.linalg.norm(value-start), alternate, value))
            _, _, alternate, chosen = min(options, key=lambda option: option[:3])
            e.orientation = Vector3f(*chosen)
            if alternate:
                p, y, r = e.deltaRotation
                e.deltaRotation = Vector3f(-p, y, r)
            previousEnd = chosen
            if int(e.flags) & 2 and i+1 < len(entries):
                previousEnd = chosen + np.asarray(e.deltaRotation)*(entries[i+1].frame-e.frame)
    return result


def makeBridge(model, outgoing, incoming, *, outgoingFrame, incomingFrame, frames, fps,
               joints=None, name='bridge.key'):
    """Writeable one-shot bridge between absolute local poses, with smooth eased quaternion samples."""
    _times((outgoingFrame, incomingFrame))
    if not isinstance(frames, int) or frames < 2 or not np.isfinite(fps) or fps <= 0:
        raise ValueError('bridge needs at least two frames and a positive finite fps')
    bridge = Key(name)
    bridge.numFrames, bridge.fps = frames, fps
    bridge.flags, bridge.nodeTypes = KeyFlag.NoLoop, incoming.nodeTypes
    selected = list(_indices(model, joints))
    bridge.numJoints = max(outgoing.numJoints, incoming.numJoints)
    for j in selected:
        sources = [track for track in (keyTrack(incoming, j), keyTrack(outgoing, j)) if track]
        if not sources and joints is None:
            continue
        a, rotA = _values(model, outgoing, j, outgoingFrame)
        b, rotB = _values(model, incoming, j, incomingFrame)
        qa, qb = _quaternion(rotA), _quaternion(rotB)
        node = KeyNode()
        node.idx = j
        node.meshName = sources[0].meshName if sources else model.meshHierarchy[j].name
        previous = rotA
        for f in range(frames):
            t = f/(frames-1)
            u = t*t*(3-2*t)
            e = Keyframe()
            e.frame = f
            e.position = Vector3f(*((1-u)*a+u*b))
            target = rotA if f == 0 else rotB if f == frames-1 else _pyr(_slerp(qa, qb, u))
            current = np.asarray(nearestEuler(previous, target))
            e.orientation = Vector3f(*current)
            if node.keyframes:
                prev = node.keyframes[-1]
                prev.deltaPosition = Vector3f(*(np.asarray(e.position)-prev.position))
                prev.deltaRotation = Vector3f(*(current-previous))
                prev.flags = int(any(prev.deltaPosition)) | (2 if any(prev.deltaRotation) else 0)
            previous = current
            node.keyframes.append(e)
        bridge.nodes.append(node)
        bridge.numJoints = max(bridge.numJoints, j+1)
    # Endpoints share the actual Euler branches of their respective stance during fades.
    return rebranchKey(model, bridge, [BlendAnchor(0, outgoing, outgoingFrame),
                                        BlendAnchor(frames-1, incoming, incomingFrame)], joints=selected)
