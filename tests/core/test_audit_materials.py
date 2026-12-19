# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for retail MAT safety/craft checks and paired 8-bit/16-bit GOB edition audits."""
import contextlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np

from fixtures import INDEX8, RGB565, RGBA32, cmp_bytes, mat_bytes
from sith.audit.materials import auditEditions, auditMatData, auditMats, main as cli_main, readGobDirectory
from sith.material.cmp import ColorMap
from sith.material.matWriter import MatCel, encodeMat, encodeSkyMat


def make_gob(path: Path, members, *, directory_at_end: bool = True):
    """Build a valid JK/MotS version-20 GOB archive (optionally with directory at end)."""
    entry_struct = struct.Struct('<II128s')
    if directory_at_end:
        payload = bytearray()
        records = []
        offset = 12
        for name, data in members:
            payload.extend(data)
            records.append((offset, len(data), name.encode('latin1').ljust(128, b'\0')))
            offset += len(data)
        directory_offset = offset
        out = bytearray(struct.pack('<4sII', b'GOB ', 0x14, directory_offset))
        out.extend(payload)
        out.extend(struct.pack('<I', len(records)))
        for rec in records:
            out.extend(entry_struct.pack(*rec))
    else:
        directory_offset = 12
        data_offset = 12 + 4 + len(members) * entry_struct.size
        records = []
        payload = bytearray()
        offset = data_offset
        for name, data in members:
            payload.extend(data)
            records.append((offset, len(data), name.encode('latin1').ljust(128, b'\0')))
            offset += len(data)
        out = bytearray(struct.pack('<4sII', b'GOB ', 0x14, directory_offset))
        out.extend(struct.pack('<I', len(records)))
        for rec in records:
            out.extend(entry_struct.pack(*rec))
        out.extend(payload)
    path.write_bytes(bytes(out))
    return path


def make_cmp_with_light(*, palette_entries=None, fullbright=(0, 15), hue_collapse_indices=()):
    """Build a ColorMap with 64-row light table, configurable fullbright and hue-collapse entries."""
    cmp = ColorMap()
    if palette_entries is None:
        pal = [(i, i, i) for i in range(256)]
        pal[0] = (0, 0, 0)
        pal[15] = (255, 60, 40)        # bright red (fullbright)
        pal[50] = (140, 60, 200)       # vivid purple (full light)
        pal[51] = (70, 30, 100)        # darker purple (0.5/0.6 light: keeps hue!)
        pal[60] = (150, 50, 210)       # vivid purple that will collapse to grey in light table
        pal[61] = (80, 80, 80)         # neutral grey target for collapse
        pal[70] = (100, 100, 100)      # muted grey stone
        pal[71] = (110, 108, 106)      # muted grey stone
        pal[80] = (240, 20, 220)       # loud magenta (for mip saturation outlier)
        cmp.palette = pal
    else:
        cmp.palette = list(palette_entries)
    light = np.zeros((64, 256), dtype=np.uint8)
    for row in range(64):
        for idx in range(256):
            if idx in fullbright:
                light[row, idx] = idx
            elif idx == 50 and row < 55:
                light[row, idx] = 51  # keeps purple hue at 0.5/0.6 light
            elif idx in hue_collapse_indices and row < 55:
                light[row, idx] = 61  # collapses purple to neutral grey at 0.5/0.6 light!
            else:
                light[row, idx] = idx if row >= 32 else 1  # darkens toward near-black in shadow
    cmp.lightLevels = light
    return cmp


def write_cmp(path: Path, cmp: ColorMap) -> Path:
    data = cmp_bytes(0x1e, False, cmp.lightLevels.tolist())
    # Replace palette bytes (offset 64..64+768) with our custom palette.
    buf = bytearray(data)
    for i, (r, g, b) in enumerate(cmp.palette):
        buf[64 + i * 3:64 + i * 3 + 3] = bytes((r, g, b))
    path.write_bytes(bytes(buf))
    return path


def simple_3do(materials):
    mat_rows = '\n'.join(f'  {i}: {name}' for i, name in enumerate(materials))
    return (
        'SECTION: HEADER\n3DO 2.1\n'
        f'SECTION: MODELRESOURCE\nMATERIALS {len(materials)}\n{mat_rows}\n'
        'SECTION: GEOMETRYDEF\nRADIUS 1.0\nINSERT OFFSET 0 0 0\nGEOSETS 1\nGEOSET 0\nMESHES 1\n'
        'MESH 0\nNAME box\nRADIUS 1.0\nGEOMETRYMODE 4\nLIGHTINGMODE 3\nTEXTUREMODE 3\n'
        'VERTICES 3\n0: 0 0 0 0\n1: 1 0 0 0\n2: 0 1 0 0\n'
        'TEXTURE VERTICES 3\n0: 0 0\n1: 16 0\n2: 0 16\n'
        'VERTEX NORMALS\n0: 0 0 1\n1: 0 0 1\n2: 0 0 1\n'
        'FACES 1\n0: 0 0x0 4 3 3 0 3 0,0 1,1 2,2\n'
        'FACE NORMALS\n0: 0 0 1\n'
        'SECTION: HIERARCHYDEF\nHIERARCHY NODES 1\n'
        '0: 0x0 0x0 0 -1 -1 -1 0 0 0 0 0 0 0 0 0 0 box\n'
    )


class AuditMatDataTests(unittest.TestCase):
    def test_clean_retail_4mip_rgb565_with_neutral_greys_is_clear(self):
        grey87 = np.full((32, 32, 4), (87 / 255, 87 / 255, 87 / 255, 1.0))
        data = encodeMat([MatCel(32, 32, grey87)], 'RGB565', maxMips=4, neutralGreys=True)
        res = auditMatData(data, name='stone.mat')
        self.assertEqual((res['status'], res['issue_counts']), ('clear', {}))

    def test_excess_mips_and_oversized_dimensions_are_incompatible(self):
        # 5 mips on a 32x32 MAT crashes retail 16-bit JK.EXE.
        data_5mip = encodeMat([MatCel(32, 32, np.full((32, 32, 4), 0.5))], 'RGB565', maxMips=5)
        res = auditMatData(data_5mip, name='crash.mat')
        self.assertEqual(res['status'], 'incompatible')
        self.assertEqual(res['issue_counts'], {'excess_mips': 1})
        self.assertEqual(res['findings'][0]['levels'], 5)

        # 512x64 exceeds retail 256x256 texture limit.
        data_big = encodeMat([MatCel(512, 64, np.full((64, 512, 4), 0.5))], 'RGB565', maxMips=1)
        res_big = auditMatData(data_big, name='huge.mat')
        self.assertEqual(res_big['status'], 'incompatible')
        self.assertEqual(res_big['issue_counts'], {'oversized_dimensions': 1})

    def test_sky_multiple_mips_flagged_only_for_sky(self):
        sky_bad = encodeMat([MatCel(16, 16, np.full((16, 16, 4), 0.4))], 'RGB565', maxMips=4)
        self.assertEqual(auditMatData(sky_bad, name='sky.mat', isSky=False)['issue_counts'], {})
        res_bad = auditMatData(sky_bad, name='sky.mat', isSky=True)
        self.assertEqual((res_bad['status'], res_bad['issue_counts']), ('review', {'sky_multiple_mips': 1}))

        sky_ok = encodeSkyMat([MatCel(16, 16, np.full((16, 16, 4), 0.4))], 'RGB565')
        self.assertEqual(auditMatData(sky_ok, name='sky.mat', isSky=True)['status'], 'clear')

    def test_opaque_index_zero_and_fullbright_leakage_across_all_mips(self):
        cmp = make_cmp_with_light(fullbright=(0, 15))
        # Opaque 8-bit MAT: mip 0 is clean (index 70), mip 1 leaks index 0 and fullbright index 15!
        data = mat_bytes(INDEX8, [(4, 4, [bytes([70]) * 16, bytes([0, 15, 70, 70])], False, 0)])
        res = auditMatData(data, name='wall.mat', palette=cmp, checkStoneSaturation=False)
        self.assertEqual(res['status'], 'review')
        self.assertEqual(res['issue_counts'], {'opaque_index_zero': 1, 'fullbright_leakage': 1})
        by_code = {f['code']: f for f in res['findings']}
        self.assertEqual(by_code['opaque_index_zero']['levels'], [1])
        self.assertEqual(by_code['fullbright_leakage']['indices'], [0, 15])

        # Transparent 8-bit MAT: index 0 is the transparency key and MUST NOT be flagged as opaque_index_zero
        # or fullbright_leakage when no other fullbright index is used.
        grate = mat_bytes(INDEX8, [(4, 4, [bytes([0, 70]) * 8, bytes([0, 70, 70, 70])], True, 0)])
        res_grate = auditMatData(grate, name='grate.mat', palette=cmp)
        self.assertEqual((res_grate['status'], res_grate['issue_counts']), ('clear', {}))

    def test_rgb565_pink_tinted_neutral_greys_detected(self):
        grey87 = np.full((8, 8, 4), (87 / 255, 87 / 255, 87 / 255, 1.0))
        pink = encodeMat([MatCel(8, 8, grey87)], 'RGB565', generateMipmaps=False, neutralGreys=False)
        res = auditMatData(pink, name='pink.mat')
        self.assertEqual((res['status'], res['issue_counts']), ('review', {'rgb565_pink_grey': 1}))
        self.assertEqual(res['findings'][0]['pink_texels'], 64)
        self.assertEqual(res['findings'][0]['samples'][0], {'stored_rgb': [90, 85, 90], 'neutral_rgb': [90, 89, 90]})

        # Saturated magenta (90, 0, 90) is NOT a neutral-grey rounding error!
        magenta = np.full((8, 8, 4), (90 / 255, 0.0, 90 / 255, 1.0))
        mag_mat = encodeMat([MatCel(8, 8, magenta)], 'RGB565', generateMipmaps=False, neutralGreys=False)
        self.assertEqual(auditMatData(mag_mat, name='magenta.mat')['issue_counts'], {})

    def test_muted_stone_mip_saturation_outlier(self):
        cmp = make_cmp_with_light()
        # Base mip 0 is muted grey stone (idx 70/71, sat ~ 0.02); mip 1 jumps to vivid magenta (idx 80, sat ~ 0.92).
        stone = mat_bytes(INDEX8, [(4, 4, [bytes([70, 71]) * 8, bytes([80]) * 4], False, 0)])
        res = auditMatData(stone, name='stone.mat', palette=cmp)
        self.assertEqual(res['status'], 'review')
        self.assertIn('mip_saturation_outlier', res['issue_counts'])
        outlier = next(f for f in res['findings'] if f['code'] == 'mip_saturation_outlier')
        self.assertEqual(outlier['outlier_mips'][0]['level'], 1)
        self.assertGreater(outlier['outlier_mips'][0]['mean_saturation'], 0.8)

    def test_cmp_light_table_hue_collapse_at_05_and_06(self):
        cmp = make_cmp_with_light(hue_collapse_indices=(60,))
        # Purple idx 50 darkens to darker purple idx 51 -> clear.
        good = mat_bytes(INDEX8, [(4, 4, [bytes([50]) * 16], False, 0)])
        self.assertEqual(auditMatData(good, name='good_purple.mat', palette=cmp)['issue_counts'], {})

        # Purple idx 60 collapses to neutral grey idx 61 at 0.5 and 0.6 light -> flagged at both light levels!
        bad = mat_bytes(INDEX8, [(4, 4, [bytes([60]) * 16], False, 0)])
        res = auditMatData(bad, name='collapsed.mat', palette=cmp)
        self.assertEqual(res['status'], 'review')
        self.assertEqual(res['issue_counts'], {'cmp_light_hue_collapse': 2})
        self.assertEqual([f['light'] for f in res['findings']], [0.5, 0.6])


class AuditMatsAndEditionsTests(unittest.TestCase):
    def test_audit_mats_resolves_loose_and_gob_packed_3do_materials(self):
        cmp = make_cmp_with_light()
        ok_mat = encodeMat([MatCel(8, 8, np.full((8, 8, 4), 0.5))], 'RGB565')
        bad_mat = encodeMat([MatCel(32, 32, np.full((32, 32, 4), 0.5))], 'RGB565', maxMips=5)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mat_dir = root / 'mat'
            mat_dir.mkdir()
            (mat_dir / 'ok.mat').write_bytes(ok_mat)
            (mat_dir / 'bad.mat').write_bytes(bad_mat)
            model_path = root / 'prop.3do'
            model_path.write_text(simple_3do(['ok.mat', 'bad.mat', 'missing.mat']), encoding='utf-8')

            loose = auditMats(modelPath=model_path)
            self.assertEqual(loose['status'], 'incompatible')
            self.assertEqual(loose['materials_checked'], 2)
            self.assertEqual(loose['missing_materials'], ['missing.mat'])
            self.assertEqual(loose['issue_counts'], {'missing_mat': 1, 'excess_mips': 1})

            gob = make_gob(root / 'pack.gob', [
                ('3do/prop.3do', simple_3do(['ok.mat', 'bad.mat']).encode('utf-8')),
                ('mat/ok.mat', ok_mat),
                ('mat/bad.mat', bad_mat),
            ], directory_at_end=True)
            packed = auditMats(modelPath=gob, modelMember='3do/prop.3do')
            self.assertEqual(packed['status'], 'incompatible')
            self.assertEqual(packed['materials_checked'], 2)
            self.assertEqual(packed['issue_counts'], {'excess_mips': 1})
            # Verify GOB directory at non-12 offset parsed cleanly.
            entries, dups = readGobDirectory(gob)
            self.assertEqual((len(entries), len(dups)), (3, 0))

    def test_audit_editions_clean_and_all_mismatch_modes(self):
        cmp = make_cmp_with_light()
        opaque_src = np.full((16, 16, 4), (100 / 255, 100 / 255, 100 / 255, 1.0))
        colorkey_src = opaque_src.copy()
        colorkey_src[0, 0, 3] = 0.0
        wall8 = encodeMat([MatCel(16, 16, opaque_src)], 'INDEXED', cmp)
        wall16 = encodeMat([MatCel(16, 16, opaque_src)], 'RGB565')
        grate8 = encodeMat([MatCel(16, 16, colorkey_src)], 'INDEXED', cmp)
        grate16_bad = encodeMat([MatCel(16, 16, colorkey_src)], 'RGB565')
        level_jkl = b'SECTION: HEADER\nVERSION 1\n'
        prop_3do = simple_3do(['wall.mat', 'grate.mat']).encode('utf-8')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cmp_path = write_cmp(root / 'dflt.cmp', cmp)

            # 1. Clean paired 8-bit & 16-bit GOBs: identical non-MATs, 16-bit opaque, shared 8-bit color-key.
            g8 = make_gob(root / 'pack8.gob', [
                ('jkl/lvl.jkl', level_jkl),
                ('3do/prop.3do', prop_3do),
                ('mat/wall.mat', wall8),
                ('mat/grate.mat', grate8),
            ])
            g16 = make_gob(root / 'pack16.gob', [
                ('jkl/lvl.jkl', level_jkl),
                ('3do/prop.3do', prop_3do),
                ('mat/wall.mat', wall16),
                ('mat/grate.mat', grate8),  # shared 8-bit color-keyed MAT!
            ], directory_at_end=False)
            clean = auditEditions(g8, g16, cmpPath=cmp_path)
            self.assertEqual((clean['status'], clean['issue_counts']), ('clear', {}))
            self.assertEqual(clean['totals']['non_mat_checked'], 2)
            self.assertEqual(clean['totals']['non_mat_identical'], 2)
            self.assertEqual(clean['totals']['opaque_16bit_mats'], 1)
            self.assertEqual(clean['totals']['shared_colorkey_mats'], 1)

            # 2. Broken paired GOBs: extra file, modified JKL, 16-bit MAT in 8-bit GOB, color-key lost in RGB565.
            g8_bad = make_gob(root / 'bad8.gob', [
                ('jkl/lvl.jkl', level_jkl),
                ('mat/wall.mat', wall16),  # wrong: 16-bit in 8-bit GOB!
                ('mat/grate.mat', grate8),
                ('misc/only8.dat', b'abc'),
            ])
            g16_bad = make_gob(root / 'bad16.gob', [
                ('jkl/lvl.jkl', level_jkl + b'# modified\n'),
                ('mat/wall.mat', wall16),
                ('mat/grate.mat', grate16_bad),  # wrong: RGB565 lost color key!
                ('misc/only16.dat', b'xyz'),
            ])
            broken = auditEditions(g8_bad, g16_bad, cmpPath=cmp_path)
            self.assertEqual(broken['status'], 'incompatible')
            for code in ('missing_in_16bit', 'missing_in_8bit', 'non_mat_mismatch',
                         'non_8bit_in_8bit_edition', 'color_key_lost_in_16bit'):
                self.assertIn(code, broken['issue_counts'])

            # 3. CLI check returns 0 on clear and 1 on incompatible.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(['editions', str(g8), str(g16), '--cmp', str(cmp_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())['status'], 'clear')


if __name__ == '__main__':
    unittest.main()
