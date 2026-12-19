# SPDX-FileCopyrightText: GPL-3.0-or-later
"""Retail JK/MotS MAT texture and dual-edition (8-bit / 16-bit GOB) audits, without Blender.

Run ``python -m sith.audit.materials --help`` for the command-line interface.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

import numpy as np

from ..material.cmp import ColorMap
from ..material.mat import ColorMode, MatType, RawMat, readMatRaw
from ..material.matWriter import fullbrightIndices, kRetailMaxMips, neutralRgb565Green
from ..model.model3doLoader import load3do

__all__ = [
    'RETAIL_MAX_MIPS', 'RETAIL_MAX_DIMENSION', 'DETAIL_LIMIT',
    'readGobDirectory', 'readGobMember', 'auditMatData', 'auditMats', 'auditEditions',
]

RETAIL_MAX_MIPS = kRetailMaxMips
RETAIL_MAX_DIMENSION = 256
DETAIL_LIMIT = 64

_GOB_MAGIC = b'GOB \x14\x00\x00\x00'
_GOB_ENTRY = struct.Struct('<II128s')
_STATUS_LEVEL = {'clear': 0, 'review': 1, 'incompatible': 2}


def _status(level: int) -> str:
    return ('clear', 'review', 'incompatible')[min(max(level, 0), 2)]


def _normalize_member(name: str) -> str:
    return name.replace('\\', '/').strip()


def _validate_member_path(member: str, *, suffix: Optional[str] = None) -> str:
    wanted = _normalize_member(member).casefold()
    if not wanted or ':' in wanted or any(p in ('', '.', '..') for p in wanted.split('/')):
        raise ValueError(f'Expected a relative GOB member path: {member!r}')
    if suffix is not None and not wanted.endswith(suffix):
        raise ValueError(f'Expected a {suffix} GOB member path: {member!r}')
    return wanted


def readGobDirectory(path: Union[Path, str]) -> Tuple[List[dict], List[dict]]:
    """Read a JK/MotS version-20 GOB directory safely (respecting header directory offset).

    Returns ``(entries, duplicates)`` where each entry has ``name`` (normalized forward-slash),
    ``raw_name``, ``key`` (casefolded), ``offset`` and ``length``.
    """
    gob_path = Path(path)
    entries: List[dict] = []
    duplicates: List[dict] = []
    seen: Dict[str, str] = {}
    with gob_path.open('rb') as gob:
        size = gob.seek(0, 2)
        gob.seek(0)
        header = gob.read(12)
        if len(header) != 12 or header[:8] != _GOB_MAGIC:
            raise ValueError(f'Expected a JK/MotS version 20 GOB archive: {gob_path.name}')
        directory, = struct.unpack_from('<I', header, 8)
        if not 12 <= directory <= size - 4:
            raise ValueError(f'Invalid GOB directory offset in {gob_path.name}')
        gob.seek(directory)
        count, = struct.unpack('<I', gob.read(4))
        directory_end = directory + 4 + count * _GOB_ENTRY.size
        if directory_end > size:
            raise ValueError(f'Truncated GOB directory in {gob_path.name}')
        for _ in range(count):
            offset, length, raw = _GOB_ENTRY.unpack(gob.read(_GOB_ENTRY.size))
            raw_name = raw.partition(b'\0')[0].decode('latin1')
            name = raw_name.replace('\\', '/')
            if (offset < 12 or offset + length > size
                    or (offset < directory_end and offset + length > directory)):
                raise ValueError(f'Invalid byte range for GOB member {name!r} in {gob_path.name}')
            key = name.casefold()
            if key in seen:
                duplicates.append({'member': name, 'first': seen[key]})
            else:
                seen[key] = name
                entries.append({'name': name, 'raw_name': raw_name, 'key': key,
                                'offset': offset, 'length': length})
    return entries, duplicates


def readGobMember(path: Union[Path, str], member: str) -> Tuple[str, bytes]:
    """Read one exact member (case-insensitive) from a version-20 GOB archive."""
    wanted = _validate_member_path(member)
    entries, duplicates = readGobDirectory(path)
    if any(dup['member'].casefold() == wanted for dup in duplicates):
        raise ValueError(f'Ambiguous GOB member: {member}')
    match = next((entry for entry in entries if entry['key'] == wanted), None)
    if match is None:
        raise ValueError(f'Missing exact GOB member: {member}')
    with Path(path).open('rb') as gob:
        gob.seek(match['offset'])
        data = gob.read(match['length'])
    if len(data) != match['length']:
        raise ValueError(f'Truncated GOB member: {member}')
    return match['name'], data


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _encoding_name(raw: RawMat) -> str:
    if raw.header.type == MatType.Color:
        return 'COLOR'
    ci = raw.header.color_info
    if ci.color_mode == ColorMode.Indexed or ci.bpp == 8:
        return 'INDEXED'
    layout = (ci.bpp, ci.red_bpp, ci.green_bpp, ci.blue_bpp, ci.alpha_bpp)
    return {
        (32, 8, 8, 8, 8): 'RGBA32',
        (24, 8, 8, 8, 0): 'RGB24',
        (16, 5, 6, 5, 0): 'RGB565',
        (16, 4, 4, 4, 4): 'RGBA4444',
        (16, 5, 5, 5, 1): 'RGBA1555',
    }.get(layout, f'PACKED_{ci.bpp}')


def _decode_level_rgb01(raw_bytes: bytes, width: int, height: int, raw: RawMat,
                        palette: Optional[ColorMap], transparent_index: Optional[int]):
    """Decode one raw mip level to (rgb_float01[N, 3], opaque_mask[N]) or (None, None)."""
    ci = raw.header.color_info
    if ci.color_mode == ColorMode.Indexed or ci.bpp == 8:
        if palette is None:
            return None, None
        idx = np.frombuffer(raw_bytes, dtype=np.uint8)
        pal = np.asarray(palette.palette, dtype=np.float64) / 255.0
        rgb = pal[idx]
        opaque = np.ones(len(idx), dtype=bool) if transparent_index is None else (idx != transparent_index)
        return rgb, opaque

    if ci.bpp == 24:
        arr = np.frombuffer(raw_bytes, dtype=np.uint8).reshape(-1, 3).astype(np.uint32)
        words = arr[:, 0] | (arr[:, 1] << 8) | (arr[:, 2] << 16)
    elif ci.bpp == 16:
        words = np.frombuffer(raw_bytes, dtype='<u2').astype(np.uint32)
    else:
        words = np.frombuffer(raw_bytes, dtype='<u4').astype(np.uint32)

    def chan(bits, shift, default=1.0):
        if bits == 0:
            return np.full(words.size, default, dtype=np.float64)
        mask = (1 << bits) - 1
        return ((words >> shift) & mask).astype(np.float64) / mask

    rgb = np.stack((chan(ci.red_bpp, ci.red_shl, 0.0),
                    chan(ci.green_bpp, ci.green_shl, 0.0),
                    chan(ci.blue_bpp, ci.blue_shl, 0.0)), axis=1)
    alpha = chan(ci.alpha_bpp, ci.alpha_shl, 1.0)
    opaque = alpha >= 0.5 if ci.alpha_bpp > 0 else np.ones(words.size, dtype=bool)
    return rgb, opaque


def _saturation_stats(rgb: np.ndarray, opaque: np.ndarray) -> Tuple[float, float]:
    """Mean and 95th-percentile HSV saturation over opaque texels."""
    if not np.any(opaque):
        return 0.0, 0.0
    vis = rgb[opaque]
    cmax = np.max(vis, axis=1)
    cmin = np.min(vis, axis=1)
    sat = np.zeros_like(cmax)
    nz = cmax > 1e-6
    sat[nz] = (cmax[nz] - cmin[nz]) / cmax[nz]
    return float(np.mean(sat)), float(np.percentile(sat, 95))


def _hue_degrees(rgb: np.ndarray) -> np.ndarray:
    """Hue in [0, 360) for (N, 3) RGB in [0, 1]; undefined where chroma == 0."""
    r, g, b = rgb[:, 0], rgb[:, 1], rgb[:, 2]
    cmax = np.max(rgb, axis=1)
    cmin = np.min(rgb, axis=1)
    delta = cmax - cmin
    hue = np.zeros_like(delta)
    nz = delta > 1e-9
    rn, gn, bn, dn = r[nz], g[nz], b[nz], delta[nz]
    mx = cmax[nz]
    h = np.empty_like(dn)
    m_r = mx == rn
    m_g = (~m_r) & (mx == gn)
    m_b = (~m_r) & (~m_g)
    h[m_r] = ((gn[m_r] - bn[m_r]) / dn[m_r]) % 6.0
    h[m_g] = ((bn[m_g] - rn[m_g]) / dn[m_g]) + 2.0
    h[m_b] = ((rn[m_b] - gn[m_b]) / dn[m_b]) + 4.0
    hue[nz] = (h * 60.0) % 360.0
    return hue


def auditMatData(data: bytes, *, name: str = '<mat>', palette: Optional[ColorMap] = None,
                 isSky: bool = False, checkStoneSaturation: bool = True,
                 lightLevels: Sequence[float] = (0.5, 0.6)) -> dict:
    """Audit one raw MAT payload for retail safety and visual craft defects.

    Checks:
    - ``excess_mips`` (incompatible): >4 mip levels on standard Texture MAT (crashes retail 16-bit).
    - ``oversized_dimensions`` (incompatible): width or height > 256.
    - ``sky_multiple_mips`` (review): sky MAT has >1 mip level (picks tiny mip at infinity).
    - ``opaque_index_zero`` (review): opaque 8-bit MAT uses palette index 0 in any mip.
    - ``fullbright_leakage`` (review): 8-bit MAT uses CMP fullbright indices (from ``fullbrightIndices``)
      across any mip level (excluding transparent key index on transparent cels).
    - ``rgb565_pink_grey`` (review): 16-bit RGB565 MAT has pink-tinted neutral greys (e.g. (90,85,90))
      from naive rounding without ``neutralGreys``.
    - ``mip_saturation_outlier`` (review): muted-stone MAT develops a saturated lower mip level.
    - ``cmp_light_hue_collapse`` (review): 8-bit MAT's chromatic texels collapse to grey or shift hue
      wildly under the CMP's light table at ``lightLevels`` (default 0.5 and 0.6).
    """
    findings: List[dict] = []
    counts: Dict[str, int] = {}
    severity = 0

    def add(level: int, code: str, **details):
        nonlocal severity
        severity = max(severity, level)
        counts[code] = counts.get(code, 0) + 1
        findings.append({'code': code, 'mat': name, **details})

    try:
        raw = readMatRaw(data)
    except (ImportError, ValueError, OSError, struct.error) as exc:
        add(2, 'unreadable_mat', detail=f'{type(exc).__name__}: {exc}'[:256])
        return {
            'name': name, 'status': 'incompatible', 'encoding': None, 'bpp': None,
            'mat_type': None, 'cel_count': 0, 'cels': [], 'issue_counts': counts,
            'findings': findings,
        }

    encoding = _encoding_name(raw)
    ci = raw.header.color_info
    is_indexed = raw.header.type != MatType.Color and (ci.color_mode == ColorMode.Indexed or ci.bpp == 8)
    is_rgb565 = (raw.header.type != MatType.Color and ci.bpp == 16
                 and ci.red_bpp == 5 and ci.green_bpp == 6 and ci.blue_bpp == 5 and ci.alpha_bpp == 0)
    fb_list = fullbrightIndices(palette) if (is_indexed and palette is not None) else None
    fb_mask = np.zeros(256, dtype=bool)
    if fb_list is not None:
        fb_mask[fb_list] = True

    cel_summaries = []
    for cel_idx, cel in enumerate(raw.cels):
        mmh = cel.header
        cel_summaries.append({
            'cel': cel_idx, 'width': mmh.width, 'height': mmh.height,
            'levels': mmh.levels, 'transparent': bool(mmh.transparent),
            'transparent_color_num': int(mmh.transparent_color_num),
        })

        # 1. Retail 4-mip crash ceiling
        if raw.header.type == MatType.Texture and mmh.levels > RETAIL_MAX_MIPS:
            add(2, 'excess_mips', cel=cel_idx, levels=mmh.levels, max_levels=RETAIL_MAX_MIPS,
                width=mmh.width, height=mmh.height)

        # 2. Retail 256x256 texture size ceiling
        if mmh.width > RETAIL_MAX_DIMENSION or mmh.height > RETAIL_MAX_DIMENSION:
            add(2, 'oversized_dimensions', cel=cel_idx, width=mmh.width, height=mmh.height,
                max_dimension=RETAIL_MAX_DIMENSION)

        # 3. Sky MAT 1-mip rule
        if isSky and mmh.levels > 1:
            add(1, 'sky_multiple_mips', cel=cel_idx, levels=mmh.levels, width=mmh.width, height=mmh.height)

        # 4 & 5. 8-bit indexed checks across all mips: opaque index-0 leakage & fullbright leakage
        if is_indexed:
            idx0_levels = []
            idx0_total = 0
            idx0_mip0_frac = 0.0
            fb_levels = []
            fb_total = 0
            fb_indices_seen = set()
            trans_idx = int(mmh.transparent_color_num) if mmh.transparent else None
            for lvl_idx, lvl_bytes in enumerate(cel.levels):
                arr = np.frombuffer(lvl_bytes, dtype=np.uint8)
                if not mmh.transparent:
                    z_count = int(np.count_nonzero(arr == 0))
                    if z_count:
                        idx0_levels.append(lvl_idx)
                        idx0_total += z_count
                        if lvl_idx == 0 and len(arr):
                            idx0_mip0_frac = z_count / len(arr)
                if fb_list is not None:
                    hits = fb_mask[arr]
                    if trans_idx is not None:
                        hits = hits & (arr != trans_idx)
                    fb_count = int(np.count_nonzero(hits))
                    if fb_count:
                        fb_levels.append(lvl_idx)
                        fb_total += fb_count
                        fb_indices_seen.update(int(v) for v in np.unique(arr[hits]))
            if idx0_total > 0:
                add(1, 'opaque_index_zero', cel=cel_idx, levels=idx0_levels, texels=idx0_total,
                    mip0_fraction=round(idx0_mip0_frac, 6))
            if fb_total > 0:
                add(1, 'fullbright_leakage', cel=cel_idx, levels=fb_levels, texels=fb_total,
                    indices=sorted(fb_indices_seen)[:32], unique_indices=len(fb_indices_seen))

        # 6. RGB565 pink-tinted neutral grey detection across all mips
        if is_rgb565:
            pink_levels = []
            pink_total = 0
            green_total = 0
            samples = []
            seen_samples = set()
            for lvl_idx, lvl_bytes in enumerate(cel.levels):
                words = np.frombuffer(lvl_bytes, dtype='<u2')
                r5 = ((words >> 11) & 31).astype(np.int64)
                g6 = ((words >> 5) & 63).astype(np.int64)
                b5 = (words & 31).astype(np.int64)
                neutral_g = neutralRgb565Green(r5).astype(np.int64)
                d5 = (r5 * 255 + 15) // 31
                d6 = (g6 * 255 + 31) // 63
                near_neutral = (r5 == b5) & (g6 != neutral_g) & (np.abs(g6 - neutral_g) == 1)
                pink_mask = near_neutral & ((d5 - d6) > 2)
                green_mask = near_neutral & ((d6 - d5) > 2)
                p_cnt = int(np.count_nonzero(pink_mask))
                g_cnt = int(np.count_nonzero(green_mask))
                if p_cnt:
                    pink_levels.append(lvl_idx)
                    pink_total += p_cnt
                    if len(samples) < 8:
                        for rv, gv, ngv in zip(r5[pink_mask], g6[pink_mask], neutral_g[pink_mask]):
                            key = (int(rv), int(gv))
                            if key not in seen_samples:
                                seen_samples.add(key)
                                r8 = int((rv * 255 + 15) // 31)
                                g8 = int((gv * 255 + 31) // 63)
                                ng8 = int((ngv * 255 + 31) // 63)
                                samples.append({'stored_rgb': [r8, g8, r8], 'neutral_rgb': [r8, ng8, r8]})
                                if len(samples) >= 8:
                                    break
                green_total += g_cnt
            if pink_total > 0:
                add(1, 'rgb565_pink_grey', cel=cel_idx, levels=pink_levels,
                    pink_texels=pink_total, green_tinted_texels=green_total, samples=samples)

        # 7. Per-mip saturation outlier check on muted stone
        if checkStoneSaturation and len(cel.levels) >= 2:
            trans_idx = int(mmh.transparent_color_num) if (is_indexed and mmh.transparent) else None
            decoded_mips = []
            for lvl_idx, lvl_bytes in enumerate(cel.levels):
                w = max(1, mmh.width >> lvl_idx)
                h = max(1, mmh.height >> lvl_idx)
                rgb, opaque = _decode_level_rgb01(lvl_bytes, w, h, raw, palette, trans_idx)
                if rgb is None:
                    decoded_mips = []
                    break
                decoded_mips.append(_saturation_stats(rgb, opaque))
            if len(decoded_mips) >= 2:
                base_mean, base_p95 = decoded_mips[0]
                if base_mean <= 0.25:
                    outliers = []
                    for lvl_idx, (mip_mean, mip_p95) in enumerate(decoded_mips[1:], start=1):
                        if ((mip_mean > base_mean + 0.08 and mip_mean > base_mean * 1.5)
                                or (mip_p95 > base_p95 + 0.15 and mip_mean > base_mean + 0.04)):
                            outliers.append({
                                'level': lvl_idx,
                                'mean_saturation': round(mip_mean, 4),
                                'p95_saturation': round(mip_p95, 4),
                            })
                    if outliers:
                        add(1, 'mip_saturation_outlier', cel=cel_idx,
                            base_mean_saturation=round(base_mean, 4),
                            base_p95_saturation=round(base_p95, 4),
                            outlier_mips=outliers)

        # 8. 8-bit CMP light-table hue-collapse check at 0.5 / 0.6 light
        if is_indexed and palette is not None and getattr(palette, 'lightLevels', None) is not None and cel.levels:
            ll = np.asarray(palette.lightLevels)
            if ll.shape == (64, 256):
                pal01 = np.asarray(palette.palette, dtype=np.float64) / 255.0
                arr = np.frombuffer(cel.levels[0], dtype=np.uint8)
                if mmh.transparent:
                    arr = arr[arr != int(mmh.transparent_color_num)]
                if len(arr):
                    base_rgb = pal01[arr]
                    bmax = np.max(base_rgb, axis=1)
                    bmin = np.min(base_rgb, axis=1)
                    bchroma = bmax - bmin
                    bsat = np.divide(bchroma, bmax, out=np.zeros_like(bchroma), where=bmax > 1e-6)
                    chromatic = (bchroma >= 0.15) & (bsat >= 0.25) & (bmax >= 0.15)
                    chrom_count = int(np.count_nonzero(chromatic))
                    if chrom_count > 0:
                        chrom_idx = arr[chromatic]
                        chrom_rgb = base_rgb[chromatic]
                        chrom_sat = bsat[chromatic]
                        chrom_hue = _hue_degrees(chrom_rgb)
                        for light in lightLevels:
                            row = max(0, min(63, int(round(float(light) * 63))))
                            lit_idx = ll[row, chrom_idx]
                            lit_rgb = pal01[lit_idx]
                            lmax = np.max(lit_rgb, axis=1)
                            lmin = np.min(lit_rgb, axis=1)
                            lchroma = lmax - lmin
                            lsat = np.divide(lchroma, lmax, out=np.zeros_like(lchroma), where=lmax > 1e-6)
                            lit_hue = _hue_degrees(lit_rgb)
                            dhue = np.abs(lit_hue - chrom_hue)
                            dhue = np.minimum(dhue, 360.0 - dhue)
                            desat_collapse = (lchroma < 0.05) | (lsat < 0.35 * chrom_sat)
                            hue_shift = (lchroma >= 0.05) & (dhue > 45.0)
                            collapsed = desat_collapse | hue_shift
                            col_count = int(np.count_nonzero(collapsed))
                            frac = col_count / chrom_count
                            if col_count > 0 and frac >= 0.10:
                                samples = []
                                seen_idx = set()
                                for si, li in zip(chrom_idx[collapsed], lit_idx[collapsed]):
                                    key = int(si)
                                    if key not in seen_idx:
                                        seen_idx.add(key)
                                        samples.append({
                                            'index': key,
                                            'lit_index': int(li),
                                            'base_rgb': [int(c) for c in palette.palette[key]],
                                            'lit_rgb': [int(c) for c in palette.palette[int(li)]],
                                        })
                                        if len(samples) >= 8:
                                            break
                                add(1, 'cmp_light_hue_collapse', cel=cel_idx,
                                    light=round(float(light), 3), light_row=row,
                                    collapsed_texels=col_count, chromatic_texels=chrom_count,
                                    collapsed_fraction=round(frac, 4), samples=samples)

    return {
        'name': name,
        'status': _status(severity),
        'encoding': encoding,
        'bpp': int(ci.bpp),
        'mat_type': int(raw.header.type),
        'cel_count': len(cel_summaries),
        'cels': cel_summaries,
        'issue_counts': counts,
        'findings': findings,
    }


def _find_loose_mat(mat_name: str, search_dirs: Sequence[Path]) -> Optional[Path]:
    wanted = Path(mat_name).name.casefold()
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        matches = [p for p in folder.iterdir() if p.is_file() and p.name.casefold() == wanted]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f'Ambiguous MAT {mat_name!r} in {folder}')
    return None


def _find_gob_mat(gob_path: Path, entries: List[dict], mat_name: str) -> Optional[dict]:
    normalized = _normalize_member(mat_name).casefold()
    basename = Path(normalized).name
    candidates = [e for e in entries if e['key'] == normalized or e['key'] == f'mat/{basename}']
    if not candidates:
        candidates = [e for e in entries if Path(e['key']).name == basename and e['key'].endswith('.mat')]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        exact = [e for e in candidates if e['key'] == f'mat/{basename}']
        if len(exact) == 1:
            return exact[0]
        raise ValueError(f'Ambiguous MAT {mat_name!r} inside GOB {gob_path.name}')
    return None


def auditMats(*, matPaths: Sequence[Union[Path, str]] = (), matDir: Optional[Union[Path, str]] = None,
              modelPath: Optional[Union[Path, str]] = None, modelMember: Optional[str] = None,
              palette: Optional[Union[ColorMap, Path, str]] = None,
              skyMats: Iterable[str] = (), skyAll: bool = False,
              checkStoneSaturation: bool = True,
              lightLevels: Sequence[float] = (0.5, 0.6)) -> dict:
    """Audit loose MAT files, a folder of MATs, or every MAT referenced by a loose/packed 3DO."""
    if not matPaths and matDir is None and modelPath is None:
        raise ValueError('Supply matPaths, matDir, or modelPath')
    cmp_obj: Optional[ColorMap] = None
    if isinstance(palette, ColorMap):
        cmp_obj = palette
    elif palette is not None:
        cmp_obj = ColorMap.load(palette)

    sky_set = {Path(str(s)).name.casefold() for s in skyMats}
    items: List[Tuple[str, bytes]] = []
    missing: List[str] = []
    source_info: dict = {}

    if modelPath is not None:
        mp = Path(modelPath)
        if modelMember is not None:
            member_name, model_bytes = readGobMember(mp, modelMember)
            with TemporaryDirectory() as tmp:
                temp_3do = Path(tmp) / 'model.3do'
                temp_3do.write_bytes(model_bytes)
                model = load3do(temp_3do)[0]
            entries, _ = readGobDirectory(mp)
            source_info = {'model': member_name, 'gob': str(mp), 'referenced_materials': list(model.materials)}
            search_dirs = [Path(matDir)] if matDir is not None else []
            for mat_name in model.materials:
                found_loose = _find_loose_mat(mat_name, search_dirs) if search_dirs else None
                if found_loose is not None:
                    items.append((mat_name, found_loose.read_bytes()))
                    continue
                gob_entry = _find_gob_mat(mp, entries, mat_name)
                if gob_entry is None:
                    missing.append(mat_name)
                else:
                    with mp.open('rb') as gob:
                        gob.seek(gob_entry['offset'])
                        items.append((gob_entry['name'], gob.read(gob_entry['length'])))
        else:
            if mp.suffix.casefold() == '.gob':
                raise ValueError('A .gob modelPath requires modelMember')
            model = load3do(mp)[0]
            source_info = {'model': str(mp), 'referenced_materials': list(model.materials)}
            search_dirs = [Path(matDir)] if matDir is not None else [mp.parent / 'mat', mp.parent]
            for mat_name in model.materials:
                found = _find_loose_mat(mat_name, search_dirs)
                if found is None:
                    missing.append(mat_name)
                else:
                    items.append((found.name, found.read_bytes()))
    else:
        if matDir is not None:
            folder = Path(matDir)
            if not folder.is_dir():
                raise ValueError(f'MAT directory does not exist: {folder}')
            source_info['mat_dir'] = str(folder)
            for p in sorted(folder.iterdir(), key=lambda x: (x.name.casefold(), x.name)):
                if p.is_file() and p.suffix.casefold() == '.mat':
                    items.append((p.name, p.read_bytes()))
        for raw_path in matPaths:
            p = Path(raw_path)
            if not p.is_file():
                raise ValueError(f'MAT file does not exist: {p}')
            items.append((p.name, p.read_bytes()))

    if not items and not missing:
        raise ValueError('No MAT files found to audit')

    all_findings: List[dict] = []
    counts: Dict[str, int] = {}
    per_mat: List[dict] = []
    severity = 0

    for mat_name in missing:
        severity = max(severity, 2)
        counts['missing_mat'] = counts.get('missing_mat', 0) + 1
        all_findings.append({'code': 'missing_mat', 'mat': mat_name, 'detail': 'MAT referenced by 3DO was not found'})

    for mat_name, data in items:
        is_sky = skyAll or Path(mat_name).name.casefold() in sky_set
        res = auditMatData(data, name=mat_name, palette=cmp_obj, isSky=is_sky,
                           checkStoneSaturation=checkStoneSaturation, lightLevels=lightLevels)
        severity = max(severity, _STATUS_LEVEL[res['status']])
        for code, count in res['issue_counts'].items():
            counts[code] = counts.get(code, 0) + count
        all_findings.extend(res['findings'])
        per_mat.append({k: v for k, v in res.items() if k != 'findings'})

    return {
        'status': _status(severity),
        'source': source_info,
        'materials_checked': len(items),
        'missing_materials': missing,
        'issue_counts': counts,
        'findings': all_findings[:DETAIL_LIMIT],
        'findings_truncated': len(all_findings) > DETAIL_LIMIT,
        'materials': per_mat,
    }


def auditEditions(gob8Path: Union[Path, str], gob16Path: Union[Path, str], *,
                  cmpPath: Optional[Union[Path, str]] = None,
                  lightLevels: Sequence[float] = (0.5, 0.6)) -> dict:
    """Verify paired 8-bit and 16-bit GOB editions for exact asset parity and retail MAT rules."""
    p8, p16 = Path(gob8Path), Path(gob16Path)
    if not p8.is_file():
        raise ValueError(f'8-bit GOB does not exist: {p8}')
    if not p16.is_file():
        raise ValueError(f'16-bit GOB does not exist: {p16}')
    cmp_obj = ColorMap.load(cmpPath) if cmpPath is not None else None

    entries8, dups8 = readGobDirectory(p8)
    entries16, dups16 = readGobDirectory(p16)
    map8 = {e['key']: e for e in entries8}
    map16 = {e['key']: e for e in entries16}

    findings: List[dict] = []
    counts: Dict[str, int] = {}
    severity = 0

    def add(level: int, code: str, **details):
        nonlocal severity
        severity = max(severity, level)
        counts[code] = counts.get(code, 0) + 1
        findings.append({'code': code, **details})

    for dup in dups8:
        add(2, 'duplicate_gob_member', edition='8bit', **dup)
    for dup in dups16:
        add(2, 'duplicate_gob_member', edition='16bit', **dup)

    for key in sorted(set(map8) - set(map16)):
        add(2, 'missing_in_16bit', member=map8[key]['name'])
    for key in sorted(set(map16) - set(map8)):
        add(2, 'missing_in_8bit', member=map16[key]['name'])

    shared_keys = sorted(set(map8) & set(map16))
    non_mat_checked = 0
    non_mat_identical = 0
    mats_checked = 0
    opaque_16bit_mats = 0
    shared_colorkey_mats = 0
    alpha_16bit_colorkey_mats = 0

    with p8.open('rb') as f8, p16.open('rb') as f16:
        def read_entry(stream, entry):
            stream.seek(entry['offset'])
            return stream.read(entry['length'])

        for key in shared_keys:
            e8, e16 = map8[key], map16[key]
            d8, d16 = read_entry(f8, e8), read_entry(f16, e16)
            if not key.endswith('.mat'):
                non_mat_checked += 1
                if d8 == d16:
                    non_mat_identical += 1
                else:
                    add(2, 'non_mat_mismatch', member=e8['name'],
                        size_8bit=len(d8), size_16bit=len(d16),
                        sha256_8bit=hashlib.sha256(d8).hexdigest(),
                        sha256_16bit=hashlib.sha256(d16).hexdigest())
                continue

            mats_checked += 1
            name = e8['name']
            try:
                raw8 = readMatRaw(d8)
            except (ImportError, ValueError, struct.error) as exc:
                add(2, 'unreadable_mat', edition='8bit', member=name, detail=str(exc)[:256])
                continue
            try:
                raw16 = readMatRaw(d16)
            except (ImportError, ValueError, struct.error) as exc:
                add(2, 'unreadable_mat', edition='16bit', member=name, detail=str(exc)[:256])
                continue

            enc8 = _encoding_name(raw8)
            enc16 = _encoding_name(raw16)

            # 8-bit GOB must hold 8-bit indexed (or solid color) MATs.
            if raw8.header.type != MatType.Color and enc8 != 'INDEXED':
                add(2, 'non_8bit_in_8bit_edition', member=name, encoding=enc8, bpp=int(raw8.header.color_info.bpp))

            # Run retail MAT checks on both editions.
            res8 = auditMatData(d8, name=name, palette=cmp_obj, checkStoneSaturation=False, lightLevels=lightLevels)
            for f in res8['findings']:
                lvl = 2 if f['code'] in ('excess_mips', 'oversized_dimensions', 'unreadable_mat') else 1
                add(lvl, f['code'], edition='8bit', **{k: v for k, v in f.items() if k != 'code'})

            res16 = auditMatData(d16, name=name, palette=cmp_obj if enc16 == 'INDEXED' else None,
                                 checkStoneSaturation=False, lightLevels=lightLevels)
            for f in res16['findings']:
                # Avoid double-reporting identical 8-bit findings when the MAT is shared verbatim.
                if d8 == d16 and f['code'] not in ('excess_mips', 'oversized_dimensions'):
                    continue
                lvl = 2 if f['code'] in ('excess_mips', 'oversized_dimensions', 'unreadable_mat') else 1
                add(lvl, f['code'], edition='16bit', **{k: v for k, v in f.items() if k != 'code'})

            # Solid palette-color MATs carry no mipmap cels.
            if raw8.header.type == MatType.Color:
                if raw16.header.type == MatType.Color:
                    continue
                add(1, 'edition_mat_type_mismatch', member=name, type_8bit=int(raw8.header.type),
                    type_16bit=int(raw16.header.type))
                continue

            dims8 = [(c.header.width, c.header.height) for c in raw8.cels]
            dims16 = [(c.header.width, c.header.height) for c in raw16.cels]
            if dims8 != dims16:
                add(2, 'edition_dimension_mismatch', member=name, dims_8bit=dims8, dims_16bit=dims16)

            is_colorkey = any(bool(c.header.transparent) for c in raw8.cels)
            if is_colorkey:
                if enc16 == 'INDEXED':
                    if d8 == d16:
                        shared_colorkey_mats += 1
                    else:
                        add(2, 'shared_colorkey_mat_mismatch', member=name,
                            sha256_8bit=hashlib.sha256(d8).hexdigest(),
                            sha256_16bit=hashlib.sha256(d16).hexdigest())
                elif raw16.header.color_info.bpp == 16 and raw16.header.color_info.alpha_bpp > 0:
                    alpha_16bit_colorkey_mats += 1
                else:
                    add(2, 'color_key_lost_in_16bit', member=name, encoding_16bit=enc16,
                        bpp_16bit=int(raw16.header.color_info.bpp))
            else:
                if raw16.header.color_info.bpp == 16:
                    opaque_16bit_mats += 1
                elif enc16 == 'INDEXED':
                    add(1, 'opaque_mat_not_16bit', member=name, encoding_16bit=enc16)
                else:
                    add(2, 'unsupported_retail_bpp_in_16bit', member=name, encoding_16bit=enc16,
                        bpp_16bit=int(raw16.header.color_info.bpp))

    return {
        'status': _status(severity),
        'gob_8bit': {'path': str(p8), 'size': p8.stat().st_size, 'sha256': _sha256_file(p8)},
        'gob_16bit': {'path': str(p16), 'size': p16.stat().st_size, 'sha256': _sha256_file(p16)},
        'totals': {
            'entries_8bit': len(entries8),
            'entries_16bit': len(entries16),
            'shared_entries': len(shared_keys),
            'non_mat_checked': non_mat_checked,
            'non_mat_identical': non_mat_identical,
            'mats_checked': mats_checked,
            'opaque_16bit_mats': opaque_16bit_mats,
            'shared_colorkey_mats': shared_colorkey_mats,
            'alpha_16bit_colorkey_mats': alpha_16bit_colorkey_mats,
        },
        'issue_counts': counts,
        'findings': findings[:DETAIL_LIMIT],
        'findings_truncated': len(findings) > DETAIL_LIMIT,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    mats = sub.add_parser('mats', help='Audit loose MATs, a MAT folder, or a 3DO\'s referenced MATs')
    mats.add_argument('--mat', type=Path, action='append', default=[], help='Loose MAT path (repeatable)')
    mats.add_argument('--mat-dir', type=Path, help='Folder of MAT files (or search dir for --model)')
    mats.add_argument('--model', type=Path, help='3DO file or GOB archive containing a 3DO')
    mats.add_argument('--model-member', help='Internal 3DO path when --model is a GOB')
    mats.add_argument('--cmp', type=Path, help='CMP palette for fullbright and light-table checks')
    mats.add_argument('--sky', action='append', default=[], help='MAT filename to check as 1-mip sky (repeatable)')
    mats.add_argument('--no-stone-saturation', action='store_true', help='Disable muted-stone mip saturation check')

    ed = sub.add_parser('editions', help='Audit paired 8-bit and 16-bit GOB editions')
    ed.add_argument('gob_8bit', type=Path, help='8-bit edition GOB archive')
    ed.add_argument('gob_16bit', type=Path, help='16-bit edition GOB archive')
    ed.add_argument('--cmp', type=Path, help='Optional CMP palette for 8-bit light-table/fullbright checks')

    args = parser.parse_args(argv)
    try:
        with redirect_stdout(sys.stderr):
            if args.command == 'mats':
                report = auditMats(matPaths=args.mat, matDir=args.mat_dir, modelPath=args.model,
                                   modelMember=args.model_member, palette=args.cmp, skyMats=args.sky,
                                   checkStoneSaturation=not args.no_stone_saturation)
            else:
                report = auditEditions(args.gob_8bit, args.gob_16bit, cmpPath=args.cmp)
        sys.stdout.write(json.dumps(report, indent=2) + '\n')
    except (OSError, ValueError, ImportError) as exc:
        parser.error(str(exc))
    return int(report['status'] == 'incompatible')


if __name__ == '__main__':
    raise SystemExit(main())
