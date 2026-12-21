# Blender Sith (Coda) 1.4.0

Red's companion-model and seam tools now work alongside the portrait and texture tools in the same build. Start with the KEYs the character actually uses. Check the hierarchy, compare moving joints and inspect any remaining open rims before putting a new model in the game.

## Changes

- **Character joints.** Inspect child and sibling links, root placement and cycles. Build closure faces on open rims without replacing the source 3DO. The check for a rigid carrier includes the last frame, authored entries and interval midpoints. Incomplete strips are discarded. Missing puppet tracks are reported.
- **Companion models and animation.** Work with split rigs and stretch bands, trace COG animation calls, measure overlapping KEY layers and check slot ownership. Band generation preserves winding and handles boundary weights consistently. Dense rotation samples take the short arc across equivalent quaternion signs.
- **Portraits and materials.** Check UV coverage at the intended grid size, render matched albedo and joint previews, bake RGB565 pages and audit paired texture editions.
- **Local MCP companion.** The server exposes 23 tools by default. Explicit character roots add seven tools for character rigs and animation review. Setup and dependencies are in the matching tagged source.

## Install and verify

Use the named extension ZIP for your platform with Blender 5.0 or newer. Compare its SHA-256 with `SHA256SUMS.txt` and choose **Preferences → Add-ons → Install from Disk**. Choose one extension with ID `sith` per Blender extension repository. The MCP companion is optional and runs separately from the extension.

The platform receipts and `VALIDATION.md` attached to this release describe the checks on the packaged files. A successful closure job describes the geometry written. Check visibility in the intended pose and game, especially for partial puppet coverage or layered animation.

[GitHub release](https://github.com/CodaLilitari/blender-sith/releases/tag/v1.4.0-coda.1) · [GitLab release](https://gitlab.com/codalilitari/blender-sith/-/releases/v1.4.0-coda.1) · [Companion setup](https://github.com/CodaLilitari/blender-sith/blob/v1.4.0-coda.1/docs/MCP.md) · [Seam guide](https://github.com/CodaLilitari/blender-sith/blob/v1.4.0-coda.1/docs/seam-closures.md) · [Texture guide](https://github.com/CodaLilitari/blender-sith/blob/v1.4.0-coda.1/docs/texture-jobs.md)
