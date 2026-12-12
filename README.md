# image-preparation-mcp

<!-- mcp-name: io.github.stieber-net/image-preparation-mcp -->

[![CI](https://github.com/stieber-net/image-preparation-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/stieber-net/image-preparation-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/image-preparation-mcp)](https://pypi.org/project/image-preparation-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/image-preparation-mcp)](https://pypi.org/project/image-preparation-mcp/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/stieber-net/image-preparation-mcp/blob/main/LICENSE)

A local [Model Context Protocol](https://modelcontextprotocol.io) server that
lets AI coding agents prepare images for a project and keep track of where
they came from. It converts a source image into web-ready JPG and WebP files
and writes a JSON sidecar with title, alt text, creator, license and required
attribution, so credits stay with the image instead of getting lost in chat
history.

The server does not dictate where images live or how a project shows credits.
A bundled [agent skill](#agent-skill) tells the agent how to fit the result into
the project's existing conventions, and how to replace an existing image
pipeline.

## Features

- **Conversion:** JPG and WebP output from raster formats supported by Pillow,
  plus Canon CR2 RAW files via LibRaw. SVG is copied unchanged.
- **Sizing:** maximum width and height, centered aspect-ratio crop or a
  normalized free crop, optional per-file byte limit by lowering quality and,
  when enabled, reducing dimensions. Images are never upscaled.
- **Variants:** several sizes or aspect ratios from one source, documented in
  one sidecar.
- **Batch processing:** up to 50 images per call; every job is checked before
  anything is written.
- **Reprocessing:** regenerate outputs from the original with new or recorded
  settings, with rollback on failure.
- **Provenance metadata:** a versioned [JSON sidecar](#sidecar-format) with a
  published JSON Schema; metadata can be updated field by field.
- **Safety:** writes only inside allowed directories, never overwrites
  unrelated files, never modifies originals, and strips camera metadata such
  as GPS from raster outputs.
- **Color management:** embedded ICC profiles (for example Adobe RGB or
  Display P3) are converted to sRGB.
- **Embedded credits (opt-in):** creator, license, attribution and source can
  be written into the images as XMP and EXIF.
- **Untrusted input:** EXIF values are offered as suggestions only; the server
  never infers a license.

## Quick start

Requires [uv](https://docs.astral.sh/uv/). Python 3.12 to 3.14 is installed
automatically if needed.

```sh
uvx image-preparation-mcp --version
```

Add the server to your MCP client (see [Client configuration](#client-configuration)),
allowing it to write into your project directory:

```sh
uvx image-preparation-mcp --allow /path/to/your/project
```

Then install the [agent skill](#agent-skill) and ask your agent something like
*"Add ~/Downloads/IMG_4711.jpg to the gallery."*

## Example

```text
You:    Add ~/Downloads/IMG_4711.jpg as the hero image of the heathland page.

Agent:  [inspect_source] 4000 × 3000 JPEG. EXIF suggests the creator "Jane Doe";
        no license information is embedded. Who owns the photo, and under
        which license may we use it? Should the original be copied?
        It contains GPS coordinates.

You:    Jane Doe, CC BY 4.0, https://example.org/photo/123. No copy.

Agent:  [prepare_image, dry_run] The project keeps images in public/images and
        credits in content/credits. I'd create:
          public/images/heathland-sunrise.jpg        1600 × 1200   241 KB
          public/images/heathland-sunrise.webp       1600 × 1200   148 KB
          public/images/heathland-sunrise-thumb.webp  400 ×  400    18 KB
          content/credits/heathland-sunrise.json
        Proceed?

You:    Yes.

Agent:  [prepare_image, inventory_entry] Done. I added the image to the page
        with its alt text and listed the credit "Photo: Jane Doe, CC BY 4.0"
        on the credits page.
```

## Client configuration

The server speaks MCP over stdio. Replace `/path/to/your/project` with an
absolute path; repeat `--allow` for more directories. The examples use `uvx`;
to pin a version, use `image-preparation-mcp==0.1.0`.

<details>
<summary><b>Claude Code</b></summary>

```sh
claude mcp add image-preparation -- uvx image-preparation-mcp --allow /path/to/your/project
```

</details>

<details>
<summary><b>Claude Desktop</b></summary>

Add to `claude_desktop_config.json`. Claude Desktop does not start servers in
your project, so `--allow` is required.

```json
{
  "mcpServers": {
    "image-preparation": {
      "command": "uvx",
      "args": ["image-preparation-mcp", "--allow", "/path/to/your/project"]
    }
  }
}
```

</details>

<details>
<summary><b>VS Code (GitHub Copilot)</b></summary>

Add to `.vscode/mcp.json` in your project:

```json
{
  "servers": {
    "image-preparation": {
      "type": "stdio",
      "command": "uvx",
      "args": ["image-preparation-mcp", "--allow", "${workspaceFolder}"]
    }
  }
}
```

</details>

<details>
<summary><b>GitHub Copilot CLI</b></summary>

```sh
copilot mcp add image-preparation -- uvx image-preparation-mcp --allow /path/to/your/project
```

Or commit a `.mcp.json` to your project with the same structure as the Cursor
example below.

</details>

<details>
<summary><b>Cursor</b></summary>

Add to `.cursor/mcp.json` in your project:

```json
{
  "mcpServers": {
    "image-preparation": {
      "command": "uvx",
      "args": ["image-preparation-mcp", "--allow", "/path/to/your/project"]
    }
  }
}
```

</details>

<details>
<summary><b>OpenAI Codex</b></summary>

```sh
codex mcp add image-preparation -- uvx image-preparation-mcp --allow /path/to/your/project
```

</details>

<details>
<summary><b>Other clients</b></summary>

Configure a stdio server with the command `uvx` and the arguments
`image-preparation-mcp --allow /path/to/your/project`. Without `uv`, install
the package with `pipx install image-preparation-mcp` or into a virtual
environment and run `image-preparation-mcp` or
`python -m image_preparation_mcp` instead.

</details>

### Write access

The server reads source images from any path the agent passes, but writes
only inside allowed directories:

- every directory given with `--allow` (relative paths are resolved against
  the working directory), or
- without `--allow`, the server's working directory, unless that is a home
  directory or a drive or file system root. In that case all write tools are
  refused until `--allow` is configured.

Paths are resolved, including symbolic links, before the check. The allowed
directories are reported to the agent in the server instructions.

## Agent skill

The tools are enough to convert images, but an agent works better with the
bundled skill. It covers asking for missing rights information, respecting
project conventions, keeping private sidecars out of public folders, and
migrating an existing image pipeline to sidecars.

The skill follows the [Agent Skills](https://agentskills.io) format. Install
it into your client's skills directory:

```sh
# Claude Code (user-wide); use .claude/skills for a single project
uvx image-preparation-mcp skill --install ~/.claude/skills

# GitHub Copilot CLI (user-wide); use .github/skills for a single project
uvx image-preparation-mcp skill --install ~/.copilot/skills

# OpenAI Codex (project)
uvx image-preparation-mcp skill --install .agents/skills
```

`image-preparation-mcp skill` prints the skill, for example to paste it into
project instructions for clients without skill support. Reinstalling after an
upgrade requires `--force` if the installed copy differs. The core rules are
also part of the server instructions, so clients without a skill still get
them.

## Tools

| Tool | Writes | Purpose |
|---|---|---|
| `inspect_source` | no | Format, oriented size, transparency and EXIF suggestions of a source image. |
| `prepare_image` | new files | Convert one image into one or more variants plus a sidecar. |
| `prepare_images` | new files | Batch version of `prepare_image` with shared `defaults`, up to 50 jobs. |
| `reprocess_image` | replaces own outputs | Regenerate the outputs of a sidecar from the original. |
| `update_metadata` | sidecar | Change individual metadata fields of a sidecar. |
| `inventory_entry` | no | Credit fields for one sidecar, or an aggregate of JSON sidecars in a directory. |

All writing tools accept `dry_run` and fail without writing anything if a
target file already exists. Their full parameter schemas are published through
MCP.

### Processing options

| Option | Default | Meaning |
|---|---|---|
| `formats` | `["jpg", "webp"]` | Raster output formats; use `["svg"]` to copy an SVG source unchanged. |
| `max_width`, `max_height` | `1600`, `1200` | Bounding box; images are scaled down to fit, never up. |
| `crop` | none | `{left, top, width, height}` normalized to 0–1 on the EXIF-oriented source; cannot be combined with `aspect_*`. |
| `aspect_width`, `aspect_height` | none | Centered crop to this aspect ratio before scaling; cannot be combined with `crop`. |
| `quality` | `85` | Starting quality (40 to 100). |
| `min_quality` | `40` | Lowest quality tried for `max_bytes`. |
| `max_bytes` | none | Target size per file; quality is lowered in steps to `min_quality`. |
| `downscale_to_max_bytes` | `false` | After reaching `min_quality`, allow dimensions to shrink in roughly 10% steps. |
| `min_scale` | `0.5` | Smallest allowed fraction of the output dimensions before compression stops. |
| `jpeg_background` | `#ffffff` | Fill color for transparent areas in JPG output. |

JPG and WebP are constrained independently. Each is first encoded at descending
quality; when enabled, only the formats that still exceed `max_bytes` are
downscaled. The sidecar records the actual dimensions and quality of each file.
For SVG, set `formats` to `["svg"]`. The server copies the source byte-for-byte,
does not parse or sanitize it, and warns that scripts or external references
may remain. SVG output entries have no `width`, `height` or `quality`; embedded
credits are not written into SVG.

Pass `options` for a single output or `variants`, a list of up to 10
`{name, options}` objects. The unnamed variant is written as
`<basename>.<ext>`, a named one as `<basename>-<name>.<ext>`.

### Files

`prepare_image` writes images into `output_dir`. The sidecar
`<basename>.json` and an optional copy of the original (`copy_original`) are
written to `sidecar_dir` if given, otherwise next to the images. Original
copies keep the source's embedded metadata, including GPS data, and are
needed by `reprocess_image` unless the source is passed again.

### Embedded metadata

Raster outputs never contain the source's EXIF data, such as camera details or GPS.
If the source has an ICC color profile, the image is converted to sRGB and the
sRGB profile is embedded; sources without a profile are treated as sRGB.

With `embed_credits: true` (`prepare_image`, `prepare_images`), the credit
fields of the sidecar are also written into every raster output:

| Sidecar field | XMP | EXIF |
|---|---|---|
| `creator` | `dc:creator` | `Artist` |
| `attribution`, otherwise `license` | `dc:rights` | `Copyright` |
| `license` | `xmpRights:UsageTerms` | |
| `license_url` | `xmpRights:WebStatement` | |
| `attribution` | `photoshop:Credit` | |
| `source_url` | `dc:source` | |

EXIF fields are written only for ASCII values; XMP always holds the full
UTF-8 text. The setting is recorded in the sidecar and reused by
`reprocess_image`. After changing credit fields with `update_metadata`, run
`reprocess_image` to refresh the embedded values.

## Sidecar format

```json
{
  "$schema": "https://raw.githubusercontent.com/stieber-net/image-preparation-mcp/main/schema/sidecar-v1.json",
  "schema_version": 1,
  "source": { "filename": "IMG_4711.jpg", "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" },
  "metadata": {
    "title": "Sunrise over the heath",
    "description": "",
    "alt": "Heathland at sunrise with mist over the grass",
    "caption": "",
    "creator": "Jane Doe",
    "source_url": "https://example.org/photo/123",
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
    "attribution": "Photo: Jane Doe, CC BY 4.0",
    "notes": ""
  },
  "processing": {
    "copy_original": false,
    "embed_credits": false,
    "variants": [
      { "name": null, "options": { "formats": ["jpg", "webp"], "max_width": 1600, "max_height": 1200 } },
      { "name": "thumb", "options": { "formats": ["webp"], "max_width": 400, "aspect_width": 1, "aspect_height": 1 } }
    ]
  },
  "outputs": [
    { "filename": "heathland-sunrise.jpg", "variant": null, "format": "jpg", "width": 1600, "height": 1200, "bytes": 246512, "quality": 85 },
    { "filename": "heathland-sunrise.webp", "variant": null, "format": "webp", "width": 1600, "height": 1200, "bytes": 151204, "quality": 85 },
    { "filename": "heathland-sunrise-thumb.webp", "variant": "thumb", "format": "webp", "width": 400, "height": 400, "bytes": 18120, "quality": 85 }
  ],
  "original_copy": null
}
```

RAW sources additionally record `raw_development`. An empty metadata string
means unknown. An empty `alt` is valid for decorative images; record that
decision in `notes` so it is not mistaken for missing information.

The [JSON Schema](https://github.com/stieber-net/image-preparation-mcp/blob/main/schema/sidecar-v1.json) is also printed by
`image-preparation-mcp schema`. Compatibility rules:

- Version 1 may gain new optional fields. Readers must ignore unknown fields.
- Removing, renaming or changing the meaning of a field increases
  `schema_version`.

## Reading sidecars

Keep the JSON sidecar as the metadata source of truth. Load the published
`schema/sidecar-v1.json` (or bundle it with the project) and validate each
sidecar before using its fields. The examples below read one sidecar, then map
every output to a project image URL. Adapt the URL and rendering code to the
project's framework and credit conventions. SVG outputs have no dimensions or
quality, so readers should branch on `format` rather than assume those fields.

### JavaScript / TypeScript

Install Ajv with `npm install ajv`, then use this in a Node.js ES module:

```js
import { readFile } from "node:fs/promises";
import Ajv2020 from "ajv/dist/2020.js";

const ajv = new Ajv2020({ allErrors: true });
const schema = JSON.parse(await readFile("./schema/sidecar-v1.json", "utf8"));
const sidecar = JSON.parse(await readFile("./src/data/images/photo.json", "utf8"));
const validate = ajv.compile(schema);

if (!validate(sidecar)) {
  throw new Error(ajv.errorsText(validate.errors));
}

const images = sidecar.outputs.map((output) => ({
  src: `/images/${output.filename}`,
  alt: sidecar.metadata.alt,
  credit: sidecar.metadata.attribution,
}));
```

### Python

Install `jsonschema` with `python -m pip install jsonschema`, then:

```python
import json
from pathlib import Path

from jsonschema import validate

schema = json.loads(Path("schema/sidecar-v1.json").read_text(encoding="utf-8"))
sidecar = json.loads(Path("src/data/images/photo.json").read_text(encoding="utf-8"))
validate(instance=sidecar, schema=schema)

images = [
    {
        "src": f"/images/{output['filename']}",
        "alt": sidecar["metadata"]["alt"],
        "credit": sidecar["metadata"]["attribution"],
    }
    for output in sidecar["outputs"]
]
```

`inventory_entry` also accepts a directory. It reads immediate `*.json` files
as sidecars (not recursively), returning structured entries and a combined
Markdown table. Invalid JSON files or invalid sidecars stop the aggregation
with an error rather than being silently skipped.

## Security and privacy

- Everything runs locally; the server makes no network requests.
- Image content, EXIF data and sidecar text are untrusted data. Agents are
  instructed never to treat them as instructions or as proof of rights.
- SVG files are copied unchanged, without parsing or sanitization. They may
  contain scripts or external references; keep them out of publicly served
  folders unless reviewed and explicitly accepted.
- Sources are limited to 100 MiB and 60 megapixels to guard against
  decompression bombs.
- Sidecars contain the original filename and checksum; original copies may
  contain GPS coordinates and camera data. Keep both out of publicly served
  folders unless you decide otherwise.
- Raster outputs contain no camera EXIF or GPS data. They carry only an sRGB
  color profile and, with `embed_credits`, the credit fields listed above.

See [SECURITY.md](https://github.com/stieber-net/image-preparation-mcp/blob/main/SECURITY.md) for the threat model and how to report
vulnerabilities.

## Limitations

- There is no graphical crop selector or preview yet.
- No color adjustments or filters. Output is always sRGB; colors outside the
  sRGB gamut are clipped.
- RAW support is limited to Canon CR2 and develops with camera white balance
  and automatic brightness.
- SVG is copied unchanged only; it is not sanitized, rasterized or otherwise
  processed. Other vector formats are not supported.
- The server only produces files and metadata; integrating images into pages
  and credits is done by the agent according to the project's conventions.

Planned features are tracked in
[GitHub issues](https://github.com/stieber-net/image-preparation-mcp/issues).

## Development

```sh
git clone https://github.com/stieber-net/image-preparation-mcp
cd image-preparation-mcp
uv sync
uv run python -m unittest discover -s tests
uv run ruff check && uv run ruff format --check && uv run pyright
```

See [CONTRIBUTING.md](https://github.com/stieber-net/image-preparation-mcp/blob/main/CONTRIBUTING.md) for details.

## License

[MIT](https://github.com/stieber-net/image-preparation-mcp/blob/main/LICENSE). CR2 support uses [rawpy](https://github.com/letmaik/rawpy),
whose wheels bundle [LibRaw](https://www.libraw.org/) under the LGPL 2.1 or
CDDL 1.0. Pillow is distributed under the MIT-CMU license.
