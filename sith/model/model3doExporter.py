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

import bpy, bmesh, mathutils, os
import numpy as np
from pathlib import Path
import shutil
import tempfile

from ..types import BenchmarkMeter
from ..utils import *
from typing import Dict, List, Optional

from ..audit.budget import auditBudget, budgetWarnings
from .model3do import *
from .model3doLoader import Model3doFileFormat, Model3doFileVersion
from . import model3doWriter
from .utils import *

kDefaultLightMode   = 3
kDefaultTexMode     = 3
kDefaultVertexColor = Vector4f(0.0, 0.0, 0.0, 1.0)
kHNDefaultFlags     = 0
kHNDefaultType      = 0

def export3do(obj: bpy.types.Object, path: str, version: Model3doFileVersion, uvAbsolute: bool, exportVertexColors: bool, sync_mesh_list: bool, *, bakePivots=False, warnings=None, exportTextures=False, textureEncoding='RGBA32', texturePalette='', overwriteTextures=False, generateMipmaps=True, textureDirectory='mat', detailLevels=1, failOverBudget=False, textureDither=False, textureEditions=False, textureDirectory8bit='mat8', textureDirectory16bit='mat16', textureAvoidFullbright=False, textureMaxMips=4, textureNeutralGreys=True, classicScalar21=False, sortWalkableFacesFirst=False, logicalUVSize: Optional[int] = None, textureRgb565DitherSeed=None):
    """Build the resource from a Blender model, then write the requested version.

    ``detailLevels`` writes that many identical geosets, 1 to 4 (``setDetailLevels``).
    A 2.1 (JKDF2/MOTS) export checks the emitted model against the retail limits in
    ``sith.audit.budget``: problems become warnings, or stop the export before any file
    is written when ``failOverBudget`` is set. Other formats are not checked.

    For absolute text 2.1 UVs, ``logicalUVSize`` caps each image dimension independently.
    Omit to reuse the imported model's limit (physical pixels for ordinary models).
    Pass 0 to override an inherited limit with physical dimensions.

    ``textureEditions`` writes each MAT twice with the same name: Indexed 8-bit with the
    CMP into ``textureDirectory8bit`` and RGB565 16-bit into ``textureDirectory16bit``.
    RGB565 has no alpha and its MATs set no transparency, so texels that are transparent in
    the 8-bit edition (alpha below 0.5, index 0) are opaque in the 16-bit edition; a warning
    names it.
    Both folders resolve like ``textureDirectory`` and must be different folders: the same
    path in another case, or two paths to one folder, is refused (``_same_folder``, and again
    in ``publishExportFiles``). They are published with the model in one step.
    ``textureDither`` dithers Indexed output (``encodeMat``). ``textureAvoidFullbright`` keeps
    the palette entries the CMP never darkens out of Indexed output (``encodeMat``'s
    ``avoidFullbright``). Both apply to the 8-bit edition only.
    Set ``textureRgb565DitherSeed`` to an integer to dither RGB565 independently.
    """
    with BenchmarkMeter(' done in {:.4f} sec.'):
        print("exporting 3DO: %r..." % (path), end="")

        if classicScalar21:
            if version == Model3doFileFormat.GrimFandango:
                raise ValueError('Strict classic scalar 2.1 export applies to text 3DO only')
            version = Model3doFileVersion.Version2_1
        if exportTextures and textureEditions and version == Model3doFileFormat.GrimFandango:
            raise ValueError('8-bit and 16-bit MAT editions are for JKDF2/MOTS; Grim Fandango uses Indexed MATs only')
        if exportTextures and textureDither and not textureEditions and textureEncoding != 'INDEXED':
            raise ValueError('Dithering applies to Indexed textures; select Indexed encoding or both editions')
        if exportTextures and textureRgb565DitherSeed is not None and not textureEditions and textureEncoding != 'RGB565':
            raise ValueError('RGB565 dithering requires RGB565 encoding or both editions')
        if exportTextures and textureAvoidFullbright and not textureEditions and textureEncoding != 'INDEXED':
            raise ValueError('Avoiding fullbright colours applies to Indexed textures; select Indexed encoding or both editions')

        bpy.path.ensure_ext(path, '.3do')
        model_name = os.path.basename(path)
        model3do = makeModel3doFromObj(
            model_name, obj, uvAbsolute=uvAbsolute, exportVertexColors=exportVertexColors,
            sync_mesh_list=sync_mesh_list, bakePivots=bakePivots,
            logicalUVSize=logicalUVSize if version == Model3doFileVersion.Version2_1 else 0)
        if not model3do.meshHierarchy:
            raise ValueError('No exportable joints were found; select a model hierarchy, not only radius helpers.')
        if (version != Model3doFileVersion.Version2_1
                and sum(n.parentIdx == -1 for n in model3do.meshHierarchy) != 1):
            raise ValueError('Model hierarchy must have exactly one root outside JK 2.1')
        if version != Model3doFileFormat.GrimFandango:
            # The ordinary Sith export targets do not understand Grim's SHADOW
            # keyword. Keep it in the Blender model, but not in those files.
            for geoset in model3do.geosets:
                for mesh in geoset.meshes:
                    mesh.shadow = None
        # Copy geoset 0 after mesh sync and radius repair, and check the model as written.
        setDetailLevels(model3do, detailLevels)
        if version == Model3doFileVersion.Version2_1:
            _check_retail_budget(model3do, failOverBudget, warnings)
        header   = getExportFileHeader(f"3DO model '{os.path.basename(path)}'")
        if not exportTextures:
            model3doWriter.save3do(model3do, path, version, header, warnings=warnings,
                                   classicScalar21=classicScalar21,
                                   sortWalkableFacesFirst=sortWalkableFacesFirst)
            return

        from ..material.matExporter import prepareMatExports, publishExportFiles, ExportRollbackError

        # Prepare geometry and every image before changing final files. A bad
        # later cel or missing palette must not replace an existing model.
        destination = Path(path).absolute()
        palette = os.fspath(texturePalette)
        if palette:
            palette = bpy.path.abspath(palette)
            if not Path(palette).is_absolute():
                palette = str(destination.parent / palette)
        materials = [(_get_mat_name(slot.material), slot.material)
                     for node in model3do.meshHierarchy if node.meshIdx >= 0
                     for slot in node.obj.material_slots if slot.material is not None]
        options = dict(overwrite=overwriteTextures, generateMipmaps=generateMipmaps, warnings=warnings,
                       maxMips=textureMaxMips, neutralGreys=textureNeutralGreys)
        if textureEditions:
            indexedFolder = _texture_folder(textureDirectory8bit, destination, 'mat8')
            colorFolder = _texture_folder(textureDirectory16bit, destination, 'mat16')
            if _same_folder(indexedFolder, colorFolder):
                raise ValueError('The 8-bit and 16-bit MAT directories must differ: both editions use the same file names')
            textures = (prepareMatExports(materials, indexedFolder, 'INDEXED', palette, dither=textureDither,
                                          avoidFullbright=textureAvoidFullbright, edition='8-bit edition', **options)
                        + prepareMatExports(materials, colorFolder, 'RGB565', '', edition='16-bit edition',
                                            rgb565DitherSeed=textureRgb565DitherSeed, **options))
        else:
            if textureEncoding == 'RGB565':
                options['rgb565DitherSeed'] = textureRgb565DitherSeed
            textures = prepareMatExports(materials, _texture_folder(textureDirectory, destination, 'mat'),
                                         textureEncoding, palette, grim=version == Model3doFileFormat.GrimFandango,
                                         dither=textureDither, avoidFullbright=textureAvoidFullbright, **options)
        staging = Path(tempfile.mkdtemp(prefix='.sith-export-', dir=destination.parent))
        keepRecovery = False
        try:
            modelPath = staging / destination.name
            model3doWriter.save3do(model3do, modelPath, version, header, warnings=warnings,
                                   classicScalar21=classicScalar21,
                                   sortWalkableFacesFirst=sortWalkableFacesFirst)
            files = []
            for index, (target, data) in enumerate(textures):
                prepared = staging / f'texture-{index}'
                prepared.write_bytes(data)
                files.append((target, prepared, overwriteTextures))
            files.append((destination, modelPath, True))
            publishExportFiles(files, staging, warnings=warnings)
        except ExportRollbackError:
            keepRecovery = True
            raise
        finally:
            if not keepRecovery:
                try:
                    shutil.rmtree(staging)
                except OSError as error:
                    if warnings is not None:
                        warnings.append(f'Could not remove export temporary directory {staging}: {error}')


def _texture_folder(directory, destination: Path, default: str) -> Path:
    """Resolve a MAT folder: blend-relative // and absolute paths as given, others beside the 3DO."""
    folder = Path(bpy.path.abspath(os.fspath(directory) or default))
    return folder if folder.is_absolute() else destination.parent / folder


def _same_folder(first: Path, second: Path) -> bool:
    """Whether two folder paths can name one folder.

    True for the same resolved path ignoring case, which is one folder on case-insensitive
    volumes (the macOS and Windows defaults), and for two existing paths to one directory
    (``os.path.samefile`` also sees bind mounts, which ``resolve`` does not). Folders that do not
    exist yet are checked again by ``publishExportFiles`` once it has created them.
    """
    first, second = first.resolve(), second.resolve()
    if os.path.normcase(str(first)).casefold() == os.path.normcase(str(second)).casefold():
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _check_retail_budget(model: Model3do, fail: bool, warnings) -> None:
    """Report the emitted model against the retail JKDF2/MOTS limits (they are the same)."""
    report = auditBudget(model, 'JKDF2')
    if report['status'] == 'within_limits':
        return
    lines = budgetWarnings(report)
    if fail:
        raise ValueError('The model is over the retail JKDF2/MOTS limits: ' + '; '.join(lines))
    for line in lines:
        message = 'Over the retail JKDF2/MOTS limits: ' + line
        print('\nWarning: ' + message)
        if warnings is not None:
            warnings.append(message)


def _set_hnode_pose(node: Mesh3doNode, scale: mathutils.Vector, *, bakePivots=False):
    """Copy a local pose to a resource node without changing the Blender object."""
    # Only inherited scale affects this translation. The object's own scale is
    # already baked into its mesh vertices by _model3do_add_obj.
    scaledLocation = vectorMultiply(node.obj.location, scale)
    node.position  = Vector3f(*scaledLocation)
    node.rotation  = objRotationToPYR(node.obj)
    node.pivot     = Vector3f(0.0, 0.0, 0.0)

    # Split Blender's local origin into the engine's position/pivot convention.
    pivot = vectorMultiply(objPivot(node.obj), scale)
    if pivot.length_squared:
        node.position = Vector3f(*(scaledLocation - pivot))
        node.pivot    = Vector3f(*pivot)

    nativePivot = None if bakePivots else objNativePivot(node.obj)
    if nativePivot is not None:
        # A native pivot changes mesh coordinates, not joint-position channels.
        # Match the scale baked into compensated native vertices; descendants
        # still inherit the joint frame without this mesh-only translation.
        meshScale = vectorMultiply(scale, node.obj.scale)
        node.pivot = Vector3f(*vectorMultiply(nativePivot, meshScale))


def _get_mat_name_org(mat: bpy.types.Material) -> str:
    return mat.name.lower() if mat else ""

def _get_mat_name(mat: bpy.types.Material) -> str:
    name = _get_mat_name_org(mat)
    if not name:
        return ''
    base, separator, suffix = name.rpartition('.')
    if separator and suffix.isdigit() and base.endswith('.mat'):
        name = base
    return name if name.endswith('.mat') else name + '.mat'

def _is_aux_obj(obj: bpy.types.Object) -> bool:
    return isRadiusObj(obj) or isPivotHelperObj(obj)

def _uv_add_image_size(uv: mathutils.Vector, mat) -> mathutils.Vector:
    image = getMaterialImage(mat)
    return vectorMultiply(uv, mathutils.Vector(image.size)) if image else uv


def _find_vertex(vlist: List[Vector3f], v: Vector3f, vcolors: List[Vector4f], vcolor: Vector4f, normals: List[Vector3f], normal: Vector3f, used_in_face=(), extraValues=None, extraValue=None) -> int:
    def np_array(o):
        return np.array(o, dtype="f,f,f")
    for vidx in np.where(np_array(vlist) == np_array(v))[0]:
        if (vidx not in used_in_face and vidx < len(vcolors) and vidx < len(normals)
                and vcolors[vidx] == vcolor and normals[vidx] == normal
                and (extraValues is None or extraValues[vidx] == extraValue)):
            return vidx
    return -1


def _scaled_normal(normal, scale):
    # Cofactors also work for a flattened mesh. Reflections reverse corner order
    # below, so remove their determinant sign to keep outward-facing normals.
    result = (normal[0] * scale.y * scale.z,
              normal[1] * scale.x * scale.z,
              normal[2] * scale.x * scale.y)
    if math.prod(scale) < 0:
        result = tuple(-value for value in result)

    # Normalize the cofactors before float32 storage. A mathutils.Vector can
    # underflow small products to zero or overflow large products to infinity.
    length = math.hypot(*result)
    if not math.isfinite(length):
        raise ValueError('3DO scaled normals must be finite')
    return Vector3f(*(value / length for value in result)) if length else Vector3f(0.0, 0.0, 0.0)


def _model3do_add_mesh(model: Model3do, obj: bpy.types.Object, scale: mathutils.Vector, uvAbsolute: bool, exportVertexColors: bool, geometryMode=GeometryMode.Texture, *, bakePivots=False, logicalUVSize=0) -> int:
    """Convert mesh corners to 3DO vertex/color and UV tables, baking scale."""
    mesh = obj.data
    if mesh is None:
        return -1
    # Baked editable coordinates already include the stored native offset.
    # Do not subtract/add it: obsolete large offsets would lose float precision.
    nativePivot = None if bakePivots else objNativePivot(obj)
    # Material slots may override shared mesh materials on this object only.
    # Resolve their effective values without changing either datablock.
    materials = [slot.material for slot in obj.material_slots]

    mesh_idx = 0
    if len(model.geosets) > 0:
        mesh_idx = len(model.geosets[0].meshes)
    else:
        model.geosets.append(Model3doGeoSet())

    # Name syntax is checked by the selected writer: binary strings can contain
    # spaces, quotes and #, unlike text identifier tokens.
    mesh3do = Mesh3do(mesh_idx, mesh.name)
    mesh3do.geometryMode = geometryMode
    binary = getModel3doBinaryData(mesh, kModel3doBinaryMesh)
    originalVertices, originalFaces, originalNormals, loopNormals, vertexData = [], [], [], [], None
    if binary is not None:
        if not isinstance(binary.get('mesh'), dict) or not isinstance(binary.get('faces'), list):
            raise ValueError('Invalid Grim Fandango mesh metadata')
        mesh3do.binaryData = dict(binary['mesh'])
        mesh3do.shadow = binary.get('shadow')
        if mesh.name == binary.get('blenderName'):
            # Blender may append .001 to shared/imported mesh datablocks. That
            # display suffix must not overflow or rename the fixed MODL field.
            mesh3do.name = binary.get('name', mesh.name)
        originalVertices = mesh3do.binaryData.get('vertexData', [])
        if not isinstance(originalVertices, list):
            raise ValueError('Invalid Grim Fandango vertex metadata')
        originalFaces = binary['faces']
        if any(value is not None and not isinstance(value, dict) for value in originalFaces):
            raise ValueError('Invalid Grim Fandango face metadata')
        vertexData = mesh3do.binaryData['vertexData'] = []
        originalNormals = binary.get('normals', [])
        loopNormals = binary.get('loopNormals', [])
        if not isinstance(originalNormals, list) or not isinstance(loopNormals, list):
            raise ValueError('Invalid Grim Fandango normal metadata')
        try:
            for normals in (originalNormals, loopNormals):
                if any(not isinstance(value, (list, tuple)) or len(value) != 3 for value in normals):
                    raise ValueError('Expected three-component normals')
                validateFloat32((component for normal in normals for component in normal), 'Grim normal metadata')
        except (TypeError, ValueError) as error:
            raise ValueError('Invalid Grim Fandango normal metadata') from error

    # 1. Build the model-wide material table; faces reference this table rather
    # than Blender's per-mesh material slots.
    for mat in materials:
        name = _get_mat_name(mat)
        if len(name) > 0: # mesh could have non existing material
            if not name.endswith(".mat"):
                print(f"\nWarning: adding an extension '.mat' to the material file name '{name}'")
                name = _get_mat_name(mat)

            if not model.materials.count(name):
                model.materials.append(name)

    # 2. Read faces through BMesh so engine-specific per-face layers survive.
    # Color values still come from mesh RNA to preserve their linear-light units.
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    binaryVertices = bm.verts.layers.int.get(k3doBinaryVertex)
    binaryFaces = bm.faces.layers.int.get(k3doBinaryFace)
    binaryNormals = mesh.attributes.get(k3doBinaryNormal)

    def vertex_metadata(vertex):
        source = vertex[binaryVertices] - 1 if binaryVertices is not None else -1
        if source < -1 or source >= len(originalVertices):
            bm.free()
            raise ValueError('Invalid Grim Fandango source-vertex metadata')
        return originalVertices[source] if source >= 0 else 0

    def source_normal(vertex, current, loop_index=None):
        source = vertex[binaryVertices] - 1 if binaryVertices is not None else -1
        if not 0 <= source < len(originalNormals):
            return current
        if loop_index is None:
            # A loose vertex has no editable corner normal in Blender.
            return originalNormals[source]
        if binaryNormals is None or binaryNormals.domain != 'CORNER':
            return current
        index = binaryNormals.data[loop_index].value - 1
        if index < -1 or index >= len(loopNormals):
            bm.free()
            raise ValueError('Invalid Grim Fandango source-normal metadata')
        if index >= 0 and tuple(current) == tuple(loopNormals[index]):
            return originalNormals[source]
        return current
    active_color  = mesh.color_attributes.active_color or next(iter(mesh.color_attributes), None)
    # Imported corner layers contain no values for loose vertices. Their POINT
    # companion retains those colors; an explicitly active POINT layer wins.
    loose_colors = (
        active_color if active_color and active_color.domain == 'POINT'
        else mesh.color_attributes.get(k3doLooseColors)
    )
    if loose_colors and loose_colors.domain != 'POINT':
        loose_colors = None

    uv_layer      = bm.loops.layers.uv.verify()
    uv_units      = bm.loops.layers.int.get(k3doUvAbsolute)
    used_vertices = set()
    uv_sizes = {}
    # Custom normals and explicit sharp edges belong to corners, not vertices.
    # Ordinary imported meshes keep the existing geometric vertex normals.
    split_normals = mesh.has_custom_normals or any(edge.use_edge_sharp for edge in mesh.edges)
    corner_normals = mesh.corner_normals if split_normals else None

    for face in bm.faces:
        face3do = Mesh3doFace()
        if binaryFaces is not None and binary is not None:
            source = face[binaryFaces] - 1
            if source < -1 or source >= len(originalFaces):
                bm.free()
                raise ValueError('Invalid Grim Fandango source-face metadata')
            face3do.binaryData = originalFaces[source] if source >= 0 else None
        face3do.materialIdx = -1
        mat = None
        if face.material_index >= 0 and face.material_index < len(materials):
            mat = materials[face.material_index]
            mat_name = _get_mat_name(mat)
            face3do.materialIdx = model.materials.index(mat_name) if mat_name in model.materials else -1
            if face3do.materialIdx < 0:
                print(f"\nWarning: Couldn't find material index for mesh:'{mesh3do.name}' face:{len(mesh3do.faces)}!")
                mat = None

        face3do.type         = bmFaceGetType(face, bm)
        face3do.geometryMode = bmFaceGetGeometryMode(face, bm)
        face3do.lightMode    = bmFaceGetLightMode(face, bm)
        face3do.textureMode  = bmFaceGetTextureMode(face, bm)
        face3do.color        = bmFaceGetExtraLight(face, bm)
        face3do.normal       = _scaled_normal(face.normal, scale)

        # 3. Convert each corner, reversing winding for reflected scale. 3DO
        # stores color and normal per vertex. Coincident vertices with different
        # lighting normals or colors must remain separate to retain seams.
        loops = list(zip(face.loops, mesh.polygons[face.index].loop_indices))
        if math.prod(scale) < 0:
            loops.reverse()

        for loop, source_loop in loops:
            used_vertices.add(loop.vert.index)
            coordinate = loop.vert.co if nativePivot is None else loop.vert.co - nativePivot
            vertx  = Vector3f(*vectorMultiply(coordinate, scale))
            currentNormal = corner_normals[source_loop].vector if corner_normals is not None else loop.vert.normal
            normal = _scaled_normal(source_normal(loop.vert, currentNormal, source_loop), scale)
            color_index = loop.vert.index if active_color and active_color.domain == 'POINT' else source_loop

            # RNA exposes linear color for both byte and float attributes; BMesh
            # byte-color values are sRGB and must not be exported as linear light.
            vcolor = (
                Vector4f(*active_color.data[color_index].color)
                if exportVertexColors and active_color else kDefaultVertexColor
            )
            if not all(math.isfinite(value) for value in (*vertx, *normal, *vcolor)):
                bm.free()
                raise ValueError('3DO positions, normals and vertex colors must be finite')

            # Coincident corners may still be distinct source vertices. Welding
            # them within one polygon would create repeated indices on export.
            vidx = _find_vertex(mesh3do.vertices, vertx, mesh3do.vertexColors, vcolor,
                                mesh3do.normals, normal, face3do.vertexIdxs,
                                vertexData, vertex_metadata(loop.vert) if vertexData is not None else None)
            if vidx < 0:
                vidx = len(mesh3do.vertices)
                mesh3do.vertices.append(vertx)
                mesh3do.vertexColors.append(vcolor)
                mesh3do.normals.append(normal)
                if vertexData is not None:
                    vertexData.append(vertex_metadata(loop.vert))

            face3do.vertexIdxs.append(vidx)

            # Convert UV units only when they differ from the stored units.
            # Missing textures can leave imported UVs in pixel coordinates;
            # their layer marker prevents multiplying by image size twice.
            uv = loop[uv_layer].uv
            stored_absolute = bool(loop[uv_units]) if uv_units else False
            textured = min(int(mesh3do.geometryMode), int(face3do.geometryMode)) == 4 and mat is not None
            if uvAbsolute != stored_absolute and mat is not None:
                try:
                    if mat not in uv_sizes:
                        image = getMaterialImage(mat)
                        uv_sizes[mat] = imageUVSize(image, logicalUVSize) if image and min(image.size) > 0 else None
                    uv_size = uv_sizes[mat]
                except ValueError:
                    bm.free()
                    raise
                if uv_size is None:
                    if textured:
                        bm.free()
                        raise ValueError(f"Cannot convert UV units without a texture image for material '{mat.name}'")
                elif uvAbsolute:
                    uv = vectorMultiply(uv, uv_size)
                else:
                    uv = vectorDivide(uv, uv_size)

            uv = Vector2f(uv.x, -uv.y) # Note: Flipped v
            if not all(math.isfinite(value) for value in uv):
                bm.free()
                raise ValueError('3DO texture coordinates must be finite')
            if not mesh3do.uvs.count(uv):
                mesh3do.uvs.append(uv)

            uv_idx = mesh3do.uvs.index(uv)
            face3do.uvIdxs.append(uv_idx)

        if (face3do.binaryData is not None and not face3do.binaryData.get('texturePointer')
                and all(not any(loop[uv_layer].uv) for loop in face.loops)):
            face3do.uvIdxs = [-1] * len(face3do.vertexIdxs)
        mesh3do.faces.append(face3do)

    # 4. Retain loose vertices in recovered/vertex-only models. Use the indices
    # visited above rather than traversing potentially degenerate face adjacency.
    for vertex in bm.verts:
        if vertex.index in used_vertices:
            continue

        coordinate = vertex.co if nativePivot is None else vertex.co - nativePivot
        position = Vector3f(*vectorMultiply(coordinate, scale))
        color = (Vector4f(*loose_colors.data[vertex.index].color)
                 if exportVertexColors and loose_colors else kDefaultVertexColor)
        if not all(math.isfinite(value) for value in (*position, *color)):
            bm.free()
            raise ValueError('3DO positions and vertex colors must be finite')

        mesh3do.vertices.append(position)
        mesh3do.vertexColors.append(color)
        mesh3do.normals.append(_scaled_normal(source_normal(vertex, vertex.normal), scale))
        if vertexData is not None:
            vertexData.append(vertex_metadata(vertex))

    bm.free()

    assert len(mesh3do.vertices) == len(mesh3do.vertexColors) == len(mesh3do.normals)
    model.geosets[0].meshes.append(mesh3do)
    return mesh_idx


def _set_mesh_properties(mesh: Mesh3do, obj: bpy.types.Object, scale: mathutils.Vector, *, bakePivots=False):
    mesh.geometryMode = objGeometryMode(obj)
    if obj.is_property_set(kModel3doShadow):
        requested = bool(getattr(obj, kModel3doShadow))
        if mesh.shadow is None or bool(mesh.shadow) != requested:
            mesh.shadow = int(requested)

    radius_obj = getMeshRadiusObj(mesh, obj)
    if radius_obj is None:
        # Restored pivots move the mesh frame back to its native origin. Bound
        # the emitted local coordinates, rather than the importer's baked mesh.
        mesh.radius = (max((mathutils.Vector(v).length for v in mesh.vertices), default=0.0)
                       if bakePivots or objNativePivot(obj) is not None else objRadius(obj, scale))
    else:
        mesh.radius = radiusHelperValue(radius_obj, scale)

    try:
        mesh.lightMode = LightMode[obj.sith_model3do_light_mode]
    except:
        print(f"\nWarning: Invalid lighting mode for mesh '{mesh.name}', using default value!")
        mesh.lightMode = kDefaultLightMode

    try:
        mesh.textureMode = TextureMode[obj.sith_model3do_texture_mode]
    except:
        print(f"\nWarning: Invalid texture mode for mesh '{mesh.name}', using default value!")
        mesh.textureMode = kDefaultTexMode

def _get_obj_hnode_name(obj: bpy.types.Object):
    name = stripOrderPrefix(obj.name)
    if len(obj.sith_model3do_hnode_name) > 0:
        name = obj.sith_model3do_hnode_name

    return name

def _get_obj_hnode_idx(nodes: List[Mesh3doNode], obj: bpy.types.Object):
    if obj is not None:
        for idx, n in enumerate(nodes):
            if n.obj == obj:
                return idx
    return -1

def _get_hnode_last_sibling(first_child: Mesh3doNode, nodes: List[Mesh3doNode]):
    sidx = first_child.siblingIdx
    if sidx > -1:
        return _get_hnode_last_sibling(nodes[sidx], nodes)
    return first_child

def _model3do_add_hnode(model: Model3do, mesh_idx: int, obj: bpy.types.Object, parent: bpy.types.Object, scale: mathutils.Vector, *, bakePivots=False):
    # Build links with temporary list indices. reorderNodes() later applies the
    # requested sequence order and remaps parent/child/sibling references together.
    name               = _get_obj_hnode_name(obj)
    node               = Mesh3doNode(name)
    node.idx           = obj.sith_model3do_hnode_idx
    node.flags         = Mesh3doNodeFlags.fromHex(obj.sith_model3do_hnode_flags)
    node.type          = Mesh3doNodeType.fromHex(obj.sith_model3do_hnode_type)
    node.meshIdx       = mesh_idx
    node.parentIdx     = _get_obj_hnode_idx(model.meshHierarchy, parent)
    node.firstChildIdx = -1
    node.siblingIdx    = -1
    node.numChildren   = 0
    node.obj           = obj
    node.binaryData    = getModel3doBinaryData(obj, kModel3doBinaryNode)

    node_idx = len(model.meshHierarchy)
    if node.parentIdx > -1:
        pnode = model.meshHierarchy[node.parentIdx]
        if pnode.firstChildIdx < 0:
           pnode.firstChildIdx = node_idx
        else:
            snode = model.meshHierarchy[pnode.firstChildIdx]
            snode = _get_hnode_last_sibling(snode,  model.meshHierarchy)
            snode.siblingIdx = node_idx
        pnode.numChildren += 1

    _set_hnode_pose(node, scale, bakePivots=bakePivots)
    model.meshHierarchy.append(node)
    return node

def _model3do_add_obj(model: Model3do, obj: bpy.types.Object, parent: bpy.types.Object = None, scale: mathutils.Vector = mathutils.Vector((1.0,) * 3), uvAbsolute: bool = False, exportVertexColors: bool = False, hierarchyOnly: bool = False, *, bakePivots=False, logicalUVSize=0):
    if _is_aux_obj(obj):
        return
    if obj.type not in ('EMPTY', 'MESH'):
        validateObjInstancing(obj)
        # Unsupported leaves are harmless, but skipping a parent would also
        # discard its mesh/joint descendants and their transforms/animation.
        pending = list(obj.children)
        while pending:
            child = pending.pop()
            if _is_aux_obj(child):
                continue
            validateObjInstancing(child)
            if child.type in ('EMPTY', 'MESH'):
                raise ValueError(f"Bake or reparent joint '{child.name}' out of unsupported parent '{obj.name}' ({obj.type}) before export")
            pending.extend(child.children)
        return

    validateObjTransform(obj, scale)

    # Raw mesh data retains the authored per-face engine layers. Require live
    # geometry effects to be applied rather than silently dropping them or
    # evaluating a mesh whose custom layers may no longer correspond.
    if not hierarchyOnly and obj.type == 'MESH':
        validateMeshGeometry(obj)

    # Edit Mode owns a separate live mesh. Flush it without leaving Edit Mode
    # so exported positions, topology, UVs and bounds include the visible edits.
    if not hierarchyOnly and obj.type == 'MESH' and obj.mode == 'EDIT':
        obj.update_from_editmode()

    # Bake this object's scale and all ancestor scales into mesh geometry.
    objScale = vectorMultiply(scale, obj.scale)
    mesh_idx = -1 if hierarchyOnly else _model3do_add_mesh(
        model, obj, objScale, uvAbsolute, exportVertexColors, objGeometryMode(obj),
        bakePivots=bakePivots, logicalUVSize=logicalUVSize
    )

    # Local location is not scaled by the object's own scale in Blender; pass
    # only inherited scale here, then pass the combined scale to its children.
    node = _model3do_add_hnode(model, mesh_idx, obj, parent, scale, bakePivots=bakePivots)
    if bakePivots:
        # Stored native pivots were skipped above. Any remaining offset is the
        # existing Blender Pivot-constraint conversion. Each object owns its
        # exported mesh record, even when Blender mesh datablocks are shared.
        if mesh_idx > -1 and any(node.pivot):
            mesh = model.geosets[0].meshes[mesh_idx]
            mesh.vertices = [Vector3f(*(v[i] + node.pivot[i] for i in range(3))) for v in mesh.vertices]
        node.pivot = Vector3f(0.0, 0.0, 0.0)
    if mesh_idx > -1:
        mesh = model.geosets[0].meshes[mesh_idx]
        _set_mesh_properties(mesh, obj, objScale, bakePivots=bakePivots)

    # Add children
    for child in obj.children:
        _model3do_add_obj(
            model, child, parent=obj, scale=objScale, uvAbsolute=uvAbsolute,
            exportVertexColors=exportVertexColors, hierarchyOnly=hierarchyOnly,
            bakePivots=bakePivots, logicalUVSize=logicalUVSize
        )


def _get_model_radius(model):
    """Measure exported vertices in model space using the engine's pivot chain."""
    matrices = {}

    def world(index):
        if index not in matrices:
            # A mesh includes its own pivot translation, while its descendants
            # inherit the joint transform with that mesh pivot removed.
            node = model.meshHierarchy[index]
            local = makeRotationMatrix(*node.rotation).to_4x4()
            local.translation = node.position
            local = local @ mathutils.Matrix.Translation(node.pivot)
            if node.parentIdx >= 0:
                parent = model.meshHierarchy[node.parentIdx]
                local = world(node.parentIdx) @ mathutils.Matrix.Translation(-mathutils.Vector(parent.pivot)) @ local

            matrices[index] = local
        return matrices[index]

    # Shared parent matrices are cached so each vertex only needs its final
    # mesh-to-model transform, not another walk through the hierarchy.
    return max((
        (world(node.idx) @ mathutils.Vector(vertex)).length
        for node in model.meshHierarchy if node.meshIdx >= 0
        for vertex in model.geosets[0].meshes[node.meshIdx].vertices
    ), default=0.0)


def _valid_radius(requested, required, label):
    if not math.isfinite(requested) or requested < 0:
        raise ValueError(f"Invalid radius for '{label}': must be finite and nonnegative")
    if requested + 1e-6 >= required:
        return requested

    # Do not preserve an authored bound that clips the geometry actually exported.
    repaired = math.ceil(required * 1e6) / 1e6
    print(f"Warning: Enlarging radius for '{label}' from {requested:g} to {repaired:g} to enclose its geometry")
    return repaired


def _sync_model_meshes(model: Model3do):
    """Order meshes by their hierarchy nodes while keeping every binding valid.

    Empty joints consume no mesh slot, so mesh IDs are dense but need not equal
    node IDs when the hierarchy contains empties. All geosets use the same map.
    """
    if not model.geosets:
        return

    # 1. Every geoset must be able to use the same old-to-new mesh index map.
    mesh_count = len(model.geosets[0].meshes)
    if not all(len(geoset.meshes) == mesh_count for geoset in model.geosets):
        raise # Maybe print some error or warning

    # 2. Walk normalized node order and number only joints that own a mesh.
    index_map: Dict[int, int] = {}
    new_index = 0
    for node in model.meshHierarchy:
        if node.meshIdx >= 0:
            index_map[node.meshIdx] = new_index
            node.meshIdx = new_index # Update mesh index
            new_index += 1

    # 3. Apply the mapping to each geoset after updating the nodes' mesh bindings.
    for geoset in model.geosets:
        new_meshes: List[Optional[Mesh3do]] = [None] * mesh_count
        for old_index, mesh in enumerate(geoset.meshes):
            if old_index in index_map:
                mesh.idx = index_map[old_index]
                new_meshes[mesh.idx] = mesh

        # Unreferenced meshes have no node ordering; retain them in the unused
        # slots rather than discard resource geometry during synchronization.
        remaining_meshes = [mesh for i, mesh in enumerate(geoset.meshes) if i not in index_map]
        for i, slot in enumerate(new_meshes):
            if slot is None:
                if remaining_meshes:
                    new_meshes[i] = remaining_meshes.pop(0)
                    new_meshes[i].idx = i
                # else:
                #     raise ValueError(f"Not enough meshes to fill all slots in geoset")

        geoset.meshes = new_meshes


def _restore_slot_mesh_order(model, slots):
    """Keep independent mesh numbers for an imported JK dummy-slot layout."""
    meshes = model.geosets[0].meshes
    if (len(slots) != len(model.meshHierarchy)
            or sorted(i for i in slots if i >= 0) != list(range(len(meshes)))
            or any((node.meshIdx < 0) != (i < 0) for node, i in zip(model.meshHierarchy, slots))):
        raise ValueError('Cannot restore source mesh IDs after a layout change. Enable Sync Mesh List.')
    original = list(meshes)
    for node, index in zip(model.meshHierarchy, slots):
        if index >= 0:
            meshes[index] = original[node.meshIdx]
            meshes[index].idx = node.meshIdx = index


def makeModel3doFromObj(name: str, obj: bpy.types.Object, uvAbsolute: bool = False, exportVertexColors: bool = False, sync_mesh_list: bool = True, hierarchyOnly: bool = False, *, bakePivots=False, logicalUVSize: Optional[int] = None):
    """Collect local geometry and hierarchy; hierarchyOnly also serves KEY export."""
    if obj.type not in ('MESH', 'EMPTY'):
        raise ValueError('3DO/KEY export requires a MESH or EMPTY root object')
    if hierarchyOnly and bakePivots:
        raise ValueError('Pivot baking requires a complete 3DO mesh export')
    if hierarchyOnly or not uvAbsolute:
        logicalUVSize = 0
    elif logicalUVSize is None:
        logicalUVSize = obj.get(kModel3doLogicalUVSize, 0)
    validateLogicalUVSize(logicalUVSize)
    model = Model3do(name)
    model.binaryData = getModel3doBinaryData(obj, kModel3doBinaryModel)
    model.geosets.append(Model3doGeoSet())

    radius_obj = getModelRadiusObj(obj)

    # 1. A mesh root is a joint. An EMPTY with children is instead the model
    # wrapper: its location becomes INSERT OFFSET, not a hierarchy-node pose.
    if obj.type == 'MESH' or len(jointChildren(obj)) == 0:
        _model3do_add_obj(model, obj, uvAbsolute=uvAbsolute, exportVertexColors=exportVertexColors,
                          hierarchyOnly=hierarchyOnly, bakePivots=bakePivots, logicalUVSize=logicalUVSize)
    else:
        validateObjTransform(obj)
        rotation = makeRotationMatrix(*objRotationToPYR(obj))
        if any(abs(rotation[row][column] - (row == column)) > 1e-6
               for row in range(3) for column in range(3)):
            raise ValueError('Apply model wrapper rotation before export')

        model.insertOffset = Vector3f(*obj.location)
        for child in obj.children:
            _model3do_add_obj(
                model, child, parent=obj, scale=obj.scale, uvAbsolute=uvAbsolute,
                exportVertexColors=exportVertexColors, hierarchyOnly=hierarchyOnly,
                bakePivots=bakePivots, logicalUVSize=logicalUVSize
            )

    # 2. Normalize node order before assigning optional mesh order. KEY uses this
    # same node layout but needs neither mesh extraction nor geometry bounds.
    # Only the original isolated EMPTY may sit beside the connected tree.
    # Recheck current links and slot numbers before normalizing any indices.
    slots = obj.get(kModel3doDetachedMeshes)
    dummy = detachedDummy(model.meshHierarchy) if slots is not None and not hierarchyOnly else None
    preserve = (dummy is not None and dummy.obj.type == 'EMPTY'
                and dummy.obj.get(kModel3doDetachedSlot) == dummy.idx
                and len(slots) == len(model.meshHierarchy) and slots[dummy.idx] == -1)
    model.reorderNodes(requireRoot=not hierarchyOnly and not preserve)
    if hierarchyOnly:
        return model

    # With sync disabled, retain the imported slot map when available.
    if sync_mesh_list:
        _sync_model_meshes(model)
    elif preserve:
        _restore_slot_mesh_order(model, slots)

    # 3. Ensure mesh culling spheres enclose the geometry actually written.
    for mesh in model.geosets[0].meshes:
        required = max((mathutils.Vector(vertex).length for vertex in mesh.vertices), default=0.0)
        mesh.radius = _valid_radius(mesh.radius, required, mesh.name)

    # 4. Preserve an authored model RADIUS: it controls collision defaults, not
    # the visual enclosure. Compute a geometry bound only when none was supplied.
    if radius_obj is not None:
        model.radius = radiusHelperValue(radius_obj, obj.scale)
    elif kModel3doRadius in obj:
        radius = obj[kModel3doRadius]
        if not math.isfinite(radius) or radius < 0:
            raise ValueError('Model radius must be finite and nonnegative')
        if any(not math.isfinite(value) for value in obj.scale):
            raise ValueError('Model scale must be finite')
        model.radius = radius * max(abs(value) for value in obj.scale)
    else:
        model.radius = math.ceil(_get_model_radius(model) * 1e6) / 1e6

    if not math.isfinite(model.radius):
        raise ValueError('Model radius must be finite')

    return model
