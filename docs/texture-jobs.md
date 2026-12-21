# UV coverage, native previews and RGB565 texture jobs

Work from a copy of the exported 3DO and the exact MATs used by that model. Give the server an explicit folder containing just these MATs. It snapshots regular MATs directly in that folder, up to 512 files and 64 MiB together. Supply a CMP for indexed previews. All files must be in configured read roots. Each job writes to a new directory, checks the inputs and records output hashes. Nothing is written into the model or texture directory.

## Choose the grid

The default for a 2.1 model is physical pixels. Pass `logical_size=256` only for a renderer using a capped 256 grid. The span of each axis is the smaller of the real dimension and the cap. On a 2048 by 128 texture, a vertex with native UV (128, -64) is at the centre. For normalized 2.2 and 2.3 models, omit the cap. A high-resolution bake does not certify retail compatibility. Use `audit_mats` to check that separately.

In Blender, set **v2.1 UV Size Limit** on import. Zero uses actual image dimensions. The importer records a positive limit on the model wrapper. The default export and retail-limit check inherit it. Geometry-only conversion does not load MATs, so it cannot check actual sample coverage.

## Find the faces to inspect

```json
{
  "model_path": "/work/figure.3do",
  "mat_dir": "/work/mat",
  "logical_size": 256,
  "mip_levels": [0, 2],
  "swatch_materials": ["buckle.mat"]
}
```

Pass this to `audit_uv_coverage`. Check `audit.uv_coverage.status`. An outer `passed` means the operation ran. The response gives a short selection and the path of the full `report.json`. Geoset, mesh, face and material slot indices are zero based. Select one to eight distinct levels. Zero is the top level. Missing levels are reported separately.

A face with nonzero area can still miss every sample on the grid. Counts use a closed triangle fan with edge ties included. Declared swatches only excuse point UVs on those materials. A line, missing material, invalid index, unresolved scan or tiny triangle still merits inspection. Check actual framing and the packed art before resizing an island. This audit cannot tell whether a face is visible or whether a game will show a defect.

## Review the exported model

```json
{
  "model_path": "/work/figure.3do",
  "mat_dir": "/work/mat",
  "logical_size": 256,
  "size": 768,
  "yaw": 0,
  "center": [0, 0, 0.16],
  "span": 0.07
}
```

`render_material_preview` writes `textures/albedo.png` and `textures/joints.png`. Reuse the returned centre, span and size for other revisions. Omit centre and span for an initial automatic fit. The camera looks from +Y with Z up. Positive yaw in degrees moves toward +X. Coordinates and span are in posed 3DO units. For comparison at a joint, add `key_path` and `frame`. It applies one native KEY through the pose evaluator. Each rigid node receives a deterministic diagnostic colour. Compare borders, gaps and overlaps at the same frame. Use the existing articulation audit for a measured gap sweep.

The CPU preview shows geoset zero, first stored cel, point sampling, binary alpha at 0.5, neutral solid polygons and no lighting, vertex colours, surface translucency, culling or gameplay effects. `mip` selects a stored level and clamps to the last available level on each page. The full report records those choices. Camera size is 32 to 2048 pixels. Per-page decoded resolution is limited to 16 megapixels, with additional total and raster-work limits.

## Bake into a new MAT

For an opaque 8-bit RGB or RGBA PNG up to 4096 pixels per side, call `bake_rgb565` with `png_path`, optional `max_mips` (1 to 4 including base, default 4) and optional `dither_seed` (0 through 2147483647, omitted for no dithering). Each level is filtered before quantization. Inspect `textures/decoded.png` and the recorded mip byte counts. The output is `textures/baked.mat`.

For a local detail pass, start from a rest preview at mip zero. Paint a tightly fitted feature mask into the alpha channel of the reference PNG. Select a single, opaque RGB565 MAT with one cel. Name the target by basename. Use the same camera, UV setting and source files as the rest preview.

```json
{
  "png_path": "/work/detail.png",
  "max_mips": 4,
  "dither_seed": 610,
  "projection": {
    "model_path": "/work/figure.3do",
    "mat_dir": "/work/mat",
    "material": "face.mat",
    "logical_size": 256,
    "size": 768,
    "center": [0, 0, 0.16],
    "span": 0.07,
    "yaw": 0,
    "anchors": [[324, 160, 155, 235], [444, 160, 355, 235], [384, 295, 255, 460]],
    "strength": 0.8
  }
}
```

Each anchor is `[preview_x, preview_y, png_x, png_y]` in top-left pixels. Supply 2 to 64 points spanning both axes. Horizontal scale and translation fit the anchor pairs. Vertical placement interpolates between ordered rows. Equal preview rows use the mean of their reference heights. Bound the whole intended feature vertically. No colour is applied outside the anchored rows.

The projector uses front-facing stored normals, a triangle-ID depth buffer and the reference alpha. It skips shared raster samples, reserves representative texels on unsampled slivers and rejects triangles crossing UV tiles. This conservative point test may leave edge pixels unchanged. It cannot certify island clearance or prevent filtering across an inadequate gutter. Keep unrelated features masked. Check the x fit, row mapping, overlapping samples and number of painted texels in the report. Inspect `textures/after.png` against `textures/albedo.png`. Unpainted RGB565 words are copied from the original at each matching level. Additional levels are generated from filtered colours. Keep the original files until the new MAT has been checked at distance and in motion in the target game.
