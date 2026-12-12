# Changelog

All notable changes to this project are documented in this file. The format
is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Before 1.0, minor versions may contain breaking changes to the tools.
Sidecar compatibility follows its own `schema_version`.

## [Unreleased]

## [0.3.0] - 2026-12-12

### Added

- `preview: true` for image preparation, batches and reprocessing. Review the
  encoded output in a temporary HTML page and, for raster images, an inline
  MCP contact sheet. No project files are written; `open: true` opens the page.
- `color_adjustment` adds temperature, tint, saturation, brightness and
  contrast for raster outputs. Sidecars record image-wide defaults and
  per-variant overrides so reprocessing can reproduce the adjustments.

## [0.2.0] - 2026-12-12

### Added

- Normalized per-variant crop rectangles, exclusive with centered aspect-ratio
  cropping.
- Optional `max_bytes` downscaling after quality reaches `min_quality`, with a
  configurable `min_scale` and independent limits per output format.
- SVG sidecars: SVG sources can be copied unchanged with a warning; outputs
  record their format and byte size without raster dimensions or quality.
- Directory aggregation in `inventory_entry`, plus README reader examples for
  JavaScript/TypeScript and Python with JSON Schema validation.

## [0.1.1] - 2026-12-08

### Changed

- Agent skill: check for unsupported vector formats such as SVG early, and
  mention that a running development server may need a restart after
  migrating to build-time sidecar reading.
- README lists SVG as unsupported.
- CI no longer runs on macOS because hosted runners were rarely available.

## [0.1.0] - 2026-12-08

First public release.

### Added

- MCP server `image-preparation` with the tools `inspect_source`,
  `prepare_image`, `prepare_images`, `reprocess_image`, `update_metadata` and
  `inventory_entry`.
- JPG and WebP output with maximum size, centered aspect-ratio crop, quality
  and per-file byte limits; Canon CR2 input via rawpy/LibRaw.
- Output variants: several sizes or aspect ratios from one source in one
  sidecar.
- Batch processing of up to 50 images with a precheck before any file is
  written.
- Reprocessing from the original copy or a verified source, with rollback.
- Sidecar format version 1 with a published JSON Schema
  (`image-preparation-mcp schema`).
- Conversion of embedded ICC color profiles to sRGB.
- Optional embedding of credit metadata as XMP and EXIF (`embed_credits`);
  camera EXIF and GPS data are never copied to outputs.
- Write access restricted to directories given with `--allow`, defaulting to
  the working directory unless it is a home or root directory.
- Bundled agent skill, printed or installed with `image-preparation-mcp skill`.

[Unreleased]: https://github.com/stieber-net/image-preparation-mcp/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/stieber-net/image-preparation-mcp/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/stieber-net/image-preparation-mcp/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/stieber-net/image-preparation-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/stieber-net/image-preparation-mcp/releases/tag/v0.1.0
