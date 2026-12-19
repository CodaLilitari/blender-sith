# SPDX-License-Identifier: GPL-3.0-or-later
"""Run one native motion audit or authoring operation from a JSON job. See docs/audits/motion.md."""
import argparse
from contextlib import redirect_stdout
import json
import math
import os
import sys
import tempfile
from pathlib import Path

from .audit.bodyclearance import Attachment, BodyGeometry, auditBody
from .audit.pose import PoseLayer
from .key.armClearance import Grip, solveArmClearance
from .key.keyLoader import loadKey
from .key.keyMotion import BlendAnchor, auditInterpolation, auditTransition, makeBridge, rebranchKey
from .key.keyWriter import saveKey
from .model.model3doLoader import load3do


def _runJob(job, base, maxPairs, maxEntries):
    """Return (JSON-ready report, optional KEY). Paths in jobs resolve relative to base."""
    model = load3do(base / job['model'])[0]
    keys = {name: loadKey(base / path) for name, path in job['keys'].items()}
    operation = job['operation']
    joints = job.get('joints')
    if operation in ('whirl', 'bridge'):
        a, b = keys[job['outgoing']], keys[job['incoming']]
        if maxEntries is not None and sum(len(n.keyframes) for k in (a,b) for n in k.nodes) > maxEntries:
            raise ValueError('clip pair exceeds the worker KEY entry limit')
        if operation == 'bridge':
            key = makeBridge(model, a, b, frames=job['frames'], fps=job['fps'],
                             outgoingFrame=job['outgoingFrame'], incomingFrame=job['incomingFrame'], joints=joints)
            starts = auditTransition(model, a, key, [job['outgoingFrame']], [0], joints=joints)
            ends = auditTransition(model, key, b, [key.numFrames-1], [job['incomingFrame']], joints=joints)
            return dict(operation=operation, frames=key.numFrames, tracks=len(key.nodes),
                        crossfade=[dict(endpoint='start', **row) for row in starts]
                                  + [dict(endpoint='end', **row) for row in ends],
                        within={'bridge': auditInterpolation(model, key, joints=joints)}), key
        transitions = auditTransition(model, a, b, job['outgoingFrames'], job['incomingFrames'], joints=joints)
        within = {name: auditInterpolation(model, keys[name], joints=joints)
                  for name in dict.fromkeys((job['outgoing'], job['incoming']))}
        return dict(operation=operation, crossfade=transitions, within=within), None
    if operation == 'rebranch':
        anchors = [BlendAnchor(row['frame'], keys[row['partner']], row['partnerFrame']) for row in job['anchors']]
        key = rebranchKey(model, keys[job['key']], anchors, joints=joints)
        fades = [dict(anchor=index, partner=spec['partner'], **row)
                 for index, (anchor, spec) in enumerate(zip(anchors, job['anchors']))
                 for row in auditTransition(model, key, anchor.partner, [anchor.frame],
                                            [anchor.partnerFrame], joints=joints)]
        return dict(operation=operation, anchors=len(anchors), tracks=len(key.nodes), crossfade=fades,
                    within={job['key']:auditInterpolation(model, key, joints=joints)}), key
    if operation not in ('body', 'arms'):
        raise ValueError(f'unknown motion operation {operation!r}')
    attachments = [Attachment(row['name'], row['joint'], load3do(base / row['model'])[0], row.get('geoset', 0))
                   for row in job.get('attachments', [])]
    def body(resource):
        return BodyGeometry(resource, joints=job.get('groups'), geoset=job.get('geoset', 0),
                            attachments=attachments, samples=job.get('samples', 160),
                            probeRanges=job.get('probeRanges', []))
    geometry = body(model)
    if maxPairs is not None and job.get('pairs') is None:
        parts = len(geometry.chunks)
        if parts*(parts-1) > maxPairs:
            raise ValueError('select directed pairs for a model with more than the worker pair limit')
    def layers(specs, t):
        result = []
        for spec in specs:
            key = keys[spec['key']]
            frame = spec.get('frame', 0.) + t * spec.get('rate', 0.)
            if spec.get('clamp', True):
                frame = min(max(frame, 0.), max(0., key.numFrames-1.))
            result.append(PoseLayer.playKey(key, frame, spec.get('priority', 0), spec.get('weight', 1.)))
        return result
    def background(t):
        return layers(job.get('layers', []), t)
    if operation == 'arms':
        grips = [Grip(**row) for row in job.get('grips', [])]
        options = job.get('settings', {})
        others = [body(load3do(base / path)[0]) for path in job.get('additionalModels', [])]
        key, report = solveArmClearance(geometry, keys[job['key']], job['frames'], joints=job['joints'],
                                         pairs=job['pairs'], background=background, grips=grips,
                                         translations=job.get('translations', []),
                                         lockedFrames=job.get('lockedFrames', []), additionalBodies=others, **options)
        return dict(operation=operation, corrections=report, fps=key.fps), key
    timeline = ((t, background(t)) for t in job['frames'])
    report = auditBody(geometry, timeline, baseline=layers(job.get('baseline', []), 0),
                       pairs=job.get('pairs'), feet=job.get('feet', []), tolerance=job.get('tolerance', .0002))
    return dict(operation=operation, **report), None


def runJob(job, base, *, maxPairs=None, maxEntries=None):
    """Attach body identity, timeline units and explicit optional CI thresholds to the results."""
    if not isinstance(job, dict) or not isinstance(job.get('keys'), dict):
        raise ValueError('motion job must include a keys object')
    op = job['operation']
    limits = job.get('limits', {})
    if not isinstance(limits, dict):
        raise ValueError('limits must be an object')
    allowed = ({'shareAboveStand', 'depthAboveStand', 'footBelowStand'} if op == 'body' else
               {'remainingDepth'} if op == 'arms' else {'crossfadeDegrees', 'withinDegrees', 'jumpDegrees'})
    for name, limit in limits.items():
        if name not in allowed or type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0:
            raise ValueError(f'invalid limit {name!r} for {op!r}')
    report, key = _runJob(job, base, maxPairs, maxEntries)
    report['model'] = Path(job['model']).name
    findings = []
    measured = set()
    def check(limit, value, **location):
        measured.add(limit)
        if limit in limits and value > limits[limit]:
            findings.append(dict(check=limit, observed=value, limit=limits[limit], **location))
    fps = job.get('timelineFps', report.get('fps'))
    if fps is not None and (isinstance(fps, bool) or not math.isfinite(fps) or fps <= 0):
        raise ValueError('timelineFps must be finite and positive')
    def when(frame):
        return dict(frame=frame, seconds=frame/fps if fps else None)
    for row in report.get('pairs', []):
        pair = (row['source'], row['target'])
        row['shareSeconds'] = when(row['shareFrame'])['seconds']
        row['depthSeconds'] = when(row['depthFrame'])['seconds']
        check('shareAboveStand', row['share']-row['standShare'], pair=pair, **when(row['shareFrame']))
        check('depthAboveStand', row['depth']-row['standDepth'], pair=pair, **when(row['depthFrame']))
    for row in report.get('feet', []):
        row.update(when(row['frame']))
        check('footBelowStand', -row['lowest'], part=row['part'], **when(row['frame']))
    for row in report.get('corrections', []):
        row.update(when(row['frame']))
        check('remainingDepth', row['after'], **when(row['frame']), pair=row['worstPair'], body=row['body'])
    for row in report.get('crossfade', []):
        check('crossfadeDegrees', row['degrees'], **row)
    for name, rows in report.get('within', {}).items():
        for row in rows:
            check('withinDegrees', row['degrees'], clip=name, joint=row['joint'], frame=row['frame'], seconds=row['seconds'])
            check('jumpDegrees', row['jumpDegrees'], clip=name, joint=row['joint'], frame=row['end'], seconds=row['endSeconds'])
    missing = sorted(set(limits)-measured)
    findings.extend(dict(check=name, reason='no_measurements') for name in missing)
    report.update(limits=limits, findings=findings, status='insufficient_coverage' if missing else 'over_limits' if findings else
                  'within_limits' if limits else 'measured')
    return report, key


def writeCandidate(key, path):
    """Publish fully serialized bytes only if the requested candidate name is still unused."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.motion-', suffix='.tmp')
    os.close(fd)
    try:
        saveKey(key, name, 'Blender-Sith motion authoring')
        os.link(name, path)
    finally:
        os.unlink(name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job', type=Path)
    parser.add_argument('--output', type=Path, help='new native KEY filename for bridge, rebranch or arms')
    args = parser.parse_args(argv)
    try:
        job = json.loads(args.job.read_text(encoding='utf-8-sig'))
        editing = job['operation'] in ('bridge', 'rebranch', 'arms')
        if editing != bool(args.output):
            raise ValueError('supply --output only for bridge, rebranch and arms jobs')
        if args.output and args.output.exists():
            raise FileExistsError(f'candidate already exists: {args.output}')
        with redirect_stdout(sys.stderr):
            report, key = runJob(job, args.job.parent)
        if key is not None:
            writeCandidate(key, args.output)
            report['candidate'] = str(args.output)
        print(json.dumps(report, indent=2, allow_nan=False))
        return 1 if report['findings'] else 0
    except (ValueError, OSError, KeyError, TypeError, ImportError, IndexError, OverflowError) as exc:
        print(json.dumps(dict(status='error', error=type(exc).__name__, message=str(exc))), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
