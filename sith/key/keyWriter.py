# Sith Blender Addon
# Copyright (C) 2019-2026 Crt Vavros
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import copy
from ..text.serutils import *
from pathlib import Path
from typing import Iterable, Optional, TextIO, Tuple, Union
from .key import *
from .keyValidation import validateKeyNumericData

kRetailPaddedJoints = 64


def padKeyJoints64(key: Key) -> Key:
    """Return a copy of ``key`` with ``numJoints`` padded to 64 while keeping all tracks intact.

    Retail ``rdPuppet_BuildJointMatrices`` can read past ``aNodes[JOINTS]`` when a model has more
    nodes than ``JOINTS``. Padding ``JOINTS 64`` prevents out-of-bounds reads without altering
    ``NODES`` or any track entry.
    """
    if key.fileFormat != KeyFileFormat.Text:
        raise ValueError('JOINTS 64 padding applies to text KEY files only')
    if int(key.numJoints) > kRetailPaddedJoints:
        raise ValueError(f'Cannot pad JOINTS to {kRetailPaddedJoints}: KEY already declares {key.numJoints} joints')
    padded = copy.deepcopy(key)
    padded.numJoints = kRetailPaddedJoints
    return padded


def saveKey(key: Key, filePath: Union[Path, str], headerComment: str, *, fileFormat=KeyFileFormat.Text, padJoints64: bool = False):
    """ Saves `key` to .key file.

    With ``padJoints64=True`` (text KEY only), writes ``JOINTS 64`` while preserving ``NODES``
    and all tracks intact without mutating ``key``.
    """
    if padJoints64:
        if fileFormat != KeyFileFormat.Text:
            raise ValueError('JOINTS 64 padding applies to text KEY files only')
        if int(key.numJoints) > kRetailPaddedJoints:
            raise ValueError(f'Cannot pad JOINTS to {kRetailPaddedJoints}: KEY already declares {key.numJoints} joints')
    if fileFormat == KeyFileFormat.GrimBinary:
        from .keyBinary import encodeBinaryKey
        data = encodeBinaryKey(key)
        with open(filePath, 'wb') as stream:
            stream.write(data)
        return
    if fileFormat != KeyFileFormat.Text:
        raise ValueError(f'Unsupported KEY file format: {fileFormat}')
    for node in key.nodes:
        assertName(node.meshName)
    validateKeyNumericData(key)
    headerJoints = kRetailPaddedJoints if padJoints64 else int(key.numJoints)
    with open(filePath, 'w', encoding='utf-8') as f:
        _write_section_header(f, key, headerComment, jointsOverride=headerJoints)
        _write_section_markers(f, key)
        _write_section_keyframe_nodes(f, key)


def padKeyFilesJoints64(keyPaths: Iterable[Union[Path, str]], outDir: Union[Path, str], *,
                        overwrite: bool = False, headerComment: Optional[str] = None,
                        strictTracks: bool = True) -> dict:
    """Batch-pad text KEY files to ``JOINTS 64`` while keeping ``NODES`` and tracks intact.

    Refuses case-colliding file names before writing anything. KEYs already at ``JOINTS 64``
    are counted under ``unchanged`` and not rewritten; KEYs below 64 are written into ``outDir``
    with ``JOINTS 64`` and exact original tracks/markers preserved.
    """
    from .keyLoader import loadKey

    paths = [Path(p) for p in keyPaths]
    if not paths:
        raise ValueError('Supply at least one KEY file to pad')
    outPath = Path(outDir)
    seen = {}
    for path in paths:
        folded = path.name.casefold()
        if folded in seen:
            raise ValueError(f"Duplicate KEY file name (case-insensitive): '{seen[folded]}' and '{path.name}'")
        seen[folded] = path.name
    loaded = []
    for path in paths:
        key = loadKey(path, strictTracks=strictTracks)
        if key.fileFormat != KeyFileFormat.Text:
            raise ValueError(f"KEY '{path.name}' is not a text KEY file")
        if int(key.numJoints) > kRetailPaddedJoints:
            raise ValueError(f"KEY '{path.name}' declares {key.numJoints} joints (above {kRetailPaddedJoints})")
        loaded.append((path, key))
    if not overwrite and outPath.exists():
        existing = {entry.name.casefold(): entry.name for entry in outPath.iterdir()}
        for path, key in loaded:
            if int(key.numJoints) < kRetailPaddedJoints and path.name.casefold() in existing:
                raise ValueError(f"Destination '{outPath / existing[path.name.casefold()]}' already exists")

    outPath.mkdir(parents=True, exist_ok=True)
    written = []
    unchanged = []
    perKey = []
    for path, key in loaded:
        before = int(key.numJoints)
        if before == kRetailPaddedJoints:
            unchanged.append(path.name)
            perKey.append({'key': path.name, 'status': 'unchanged', 'joints_before': before,
                           'joints_after': before, 'tracks': len(key.nodes)})
            continue
        dest = outPath / path.name
        comment = headerComment if headerComment is not None else f"Keyframe '{path.name}' (JOINTS padded to 64)"
        saveKey(key, dest, comment, fileFormat=KeyFileFormat.Text, padJoints64=True)
        written.append(str(dest))
        perKey.append({'key': path.name, 'status': 'padded', 'joints_before': before,
                       'joints_after': kRetailPaddedJoints, 'tracks': len(key.nodes), 'output': str(dest)})
    return {
        'status': 'padded' if written else 'unchanged',
        'out_dir': str(outPath),
        'total': len(loaded),
        'padded_count': len(written),
        'unchanged_count': len(unchanged),
        'written': written,
        'unchanged': unchanged,
        'per_key': perKey,
    }

def _flags2str(flags: int) -> str:
    return '0x{:04X}'.format(flags)

def _vector_to_str(vector: Tuple[float, ...]) -> str:
    # Fixed decimals can erase small slopes or accumulate drift on long segments.
    # Float repr round-trips stored values, including negative zero and subnormals.
    return ''.join(f' {float(value)!r:>12}' for value in vector)

def _write_section_header(file: TextIO, key: Key, headerComment: str, *, jointsOverride: Optional[int] = None):
    writeCommentLine(file, headerComment)
    writeNewLine(file)

    writeSectionTitle(file, "header")
    writeKeyValue(file, "flags"  , _flags2str(key.flags)    , 6)
    writeKeyValue(file, "type"   , _flags2str(key.nodeTypes), 6)
    writeKeyValue(file, "frames" , key.numFrames            , 6)
    writeKeyValue(file, "fps"    , repr(float(key.fps))      , 6)
    writeKeyValue(file, "joints" , int(key.numJoints if jointsOverride is None else jointsOverride), 6)
    writeNewLine(file)
    writeNewLine(file)

def _write_section_markers(file: TextIO, key: Key):
    num_marker = len(key.markers)
    if num_marker < 1:
        return

    writeSectionTitle(file, "markers")
    writeKeyValue(file, "markers", num_marker)
    writeNewLine(file)

    for m in sorted(key.markers, key=lambda marker: marker.frame):
        writeKeyValue(file, repr(float(m.frame)), int(m.type))
    writeNewLine(file)
    writeNewLine(file)

def _write_section_keyframe_nodes(file: TextIO, key: Key):
    writeSectionTitle(file, "keyframe nodes")
    writeKeyValue(file, "nodes", len(key.nodes))
    writeNewLine(file)

    for n in key.nodes:
        writeKeyValue(file, "node", n.idx, 7)
        writeKeyValue(file, "mesh name", n.meshName)
        writeKeyValue(file, "entries", len(n.keyframes))
        writeNewLine(file)

        writeCommentLine(file, "num:   frame:   flags:           x:           y:           z:           p:           y:           r:")
        writeCommentLine(file, "                                dx:          dy:          dz:          dp:          dy:          dr:")
        for idx, k in enumerate(n.keyframes):
            row1 = '{:>4}:'.format(idx)
            row1 += f'{float(k.frame)!r:>12}'
            row1 += '{:>9s}'.format(_flags2str(k.flags))
            row1 += _vector_to_str(k.position)
            row1 += _vector_to_str(k.orientation)
            writeLine(file, row1)

            row2 =  " " * 23
            row2 += _vector_to_str(k.deltaPosition)
            row2 += _vector_to_str(k.deltaRotation)
            writeLine(file, row2)
        writeNewLine(file)
