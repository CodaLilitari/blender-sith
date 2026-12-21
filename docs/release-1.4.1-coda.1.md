# Blender Sith (Coda) 1.4.1

This patch corrects two decisions that affect whether a joint needs attention.

- **Motion at the end of a KEY.** Red fixed the still-pair test to include the interval from the last integer sample to `FRAMES`. A joint that only moves there now counts as moving. This closes a gap in seam analysis for looping and held tracks.
- **Reserved attachment slots.** On strict JK 2.1 loads the importer and hierarchy audit now agree on the isolated, meshless `$$$dummy` hip slot. The audit reports `reserved_slot` and retains the raw root count. Invalid links and unrelated extra roots still produce findings.

The regression suite includes final-interval motion, valid reserved slots and malformed hierarchies. The MCP companion retains 23 default tools and seven additional tools when character roots are configured.

## Installation

Install one named extension ZIP for Blender 5.0 or newer. Verify it against `SHA256SUMS.txt` and see `VALIDATION.md` for the tested environments. For MCP use the matching tagged source and restart the client after changing its configuration. Preserve the model and its actual KEY files when comparing seam reports.

[GitHub release](https://github.com/CodaLilitari/blender-sith/releases/tag/v1.4.1-coda.1) · [GitLab release](https://gitlab.com/codalilitari/blender-sith/-/releases/v1.4.1-coda.1) · [Companion setup](https://github.com/CodaLilitari/blender-sith/blob/v1.4.1-coda.1/docs/MCP.md) · [Seam guide](https://github.com/CodaLilitari/blender-sith/blob/v1.4.1-coda.1/docs/seam-closures.md) · [Texture guide](https://github.com/CodaLilitari/blender-sith/blob/v1.4.1-coda.1/docs/texture-jobs.md)
