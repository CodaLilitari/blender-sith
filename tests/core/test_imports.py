import subprocess
import sys
import unittest
from pathlib import Path


class ImportTests(unittest.TestCase):
    def test_resources_do_not_import_blender(self):
        """A fresh interpreter rejects Blender imports, rather than faking bpy."""
        code = '''
import importlib.abc
import sys
class NoBlender(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('bpy', 'bmesh', 'mathutils', 'bpy_extras'):
            raise AssertionError('Unexpected application dependency: ' + fullname)
sys.meta_path.insert(0, NoBlender())
import sith
from sith.key.keyLoader import loadKey
from sith.key.keyWriter import saveKey, padKeyJoints64, padKeyFilesJoints64
from sith.key.keyExporter import padKeyJoints64 as exporterPadKeyJoints64, padKeyFilesJoints64 as exporterPadKeyFilesJoints64
from sith.key.keyBinary import readBinaryKey, encodeBinaryKey
from sith.key.keyValidation import validateKeyForTarget
from sith.model.model3doLoader import load3do
from sith.model.model3doWriter import save3do
from sith.model.model3doEdit import sortWalkableFacesFirst
from sith.model.hierarchyTransplant import checkSlot18Safety, transplantHierarchy, transplantHierarchyFiles
from sith.model.model3doBinary import readBinary3do, encodeBinary3do
from sith.material import ColorMap, exportMat
from sith.material.mat import _read_header, _read_mipmap, readMatRaw
from sith.material.matWriter import MatCel, encodeMat
from sith.material.matExporter import prepareMatExports, publishExportFiles
from sith.types import Flag, Vector3f
from sith.audit.pose import PoseLayer, poseModel, rotationMatrix
from sith.audit.budget import auditBudget, budgetWarnings
from sith.audit.segmentation import auditSegmentation, pieceColours
from sith.audit.ground import auditCameraReading, auditFloorContact, CarriedMesh
from sith.audit.articulation import auditArticulation, referencePose, seatOffsets
from sith.audit.keylint import lintKeyHeader, scanKeyPops, keyPriorityReport, trackRegistry
from sith.audit.materials import auditMatData, auditMats, auditEditions
from sith.key.keyEuler import eulerTwin, nearestEuler, unwrapEuler
from sith.key.keyReseat import checkReseat, reseatKey, reseatKeyFiles
'''
        # Blender's embedded Python executable is blender.exe, not a Python CLI.
        if 'bpy' in sys.modules:
            from sith.material import mat
            self.assertNotIn('bpy', vars(mat))
            return
        result = subprocess.run([sys.executable, '-B', '-c', code],
                                cwd=Path(__file__).resolve().parents[2],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
