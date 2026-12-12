"""Temporary HTML previews and compact inline contact sheets."""

from __future__ import annotations

import html
import io
import math
import re
import shutil
import tempfile
import time
import uuid
import webbrowser
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .models import ProcessingOptions, SidecarOutput, Variant, WorkflowError

MAX_PREVIEW_EDGE = 1024
MAX_PREVIEW_BYTES = 512 * 1024 * 1024
PREVIEW_TTL_SECONDS = 24 * 60 * 60
_PREVIEW_DIRECTORY_PATTERN = re.compile(r"preview-[0-9a-f]{32}\Z")
_RGB_CROP_COLORS = ((214, 40, 40), (36, 99, 235), (22, 128, 60), (139, 63, 199), (228, 123, 0), (0, 139, 139))


@dataclass(frozen=True)
class PreviewOutput:
    filename: str
    format: str
    data: bytes
    width: int | None
    height: int | None
    quality: int | None


@dataclass(frozen=True)
class _PageOutput:
    filename: str
    asset: str
    format: str
    bytes: int
    width: int | None
    height: int | None
    quality: int | None


@dataclass(frozen=True)
class _PageSection:
    title: str
    outputs: tuple[_PageOutput, ...] = ()
    warnings: tuple[str, ...] = ()
    missing_metadata: tuple[str, ...] = ()
    error: str | None = None


def _preview_root() -> Path:
    temp_root = Path(tempfile.gettempdir()).resolve()
    app_root = temp_root / "image-preparation-mcp"
    preview_root = app_root / "previews"
    for directory, parent in ((app_root, temp_root), (preview_root, app_root)):
        if directory.is_symlink():
            raise WorkflowError(f"Preview directory must not be a symbolic link: {directory}")
        directory.mkdir(mode=0o700, parents=False, exist_ok=True)
        if directory.resolve().parent != parent.resolve():
            raise WorkflowError(f"Preview directory resolves outside the system temp folder: {directory}")
    return preview_root


def cleanup_expired_previews() -> None:
    cutoff = time.time() - PREVIEW_TTL_SECONDS
    for child in _preview_root().iterdir():
        if not _PREVIEW_DIRECTORY_PATTERN.fullmatch(child.name) or child.is_symlink() or not child.is_dir():
            continue
        if child.stat(follow_symlinks=False).st_mtime < cutoff:
            with suppress(FileNotFoundError):
                shutil.rmtree(child)


def crop_box(width: int, height: int, options: ProcessingOptions) -> tuple[int, int, int, int] | None:
    """Return the same source-space crop bounds used by image processing."""
    if options.crop is not None:
        crop = options.crop
        bounds = (
            math.floor(crop.left * width),
            math.floor(crop.top * height),
            math.ceil((crop.left + crop.width) * width),
            math.ceil((crop.top + crop.height) * height),
        )
    elif options.aspect_width is not None and options.aspect_height is not None:
        target_ratio = options.aspect_width / options.aspect_height
        if width / height > target_ratio:
            crop_width = max(1, round(height * target_ratio))
            left = (width - crop_width) // 2
            bounds = (left, 0, left + crop_width, height)
        else:
            crop_height = max(1, round(width / target_ratio))
            top = (height - crop_height) // 2
            bounds = (0, top, width, top + crop_height)
    else:
        return None
    return None if bounds == (0, 0, width, height) else bounds


def _compose_tiles(
    tiles: Sequence[tuple[str, Image.Image, Sequence[tuple[tuple[int, int, int, int], tuple[int, int, int]]]]],
) -> bytes:
    columns = min(len(tiles), max(1, math.ceil(math.sqrt(len(tiles) * 1.6))))
    rows = math.ceil(len(tiles) / columns)
    tile_width = min(256, MAX_PREVIEW_EDGE // columns)
    tile_height = min(220, MAX_PREVIEW_EDGE // rows)
    sheet = Image.new("RGB", (columns * tile_width, rows * tile_height), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    try:
        for index, (label, image, boxes) in enumerate(tiles):
            column, row = index % columns, index // columns
            left, top = column * tile_width, row * tile_height
            draw.rectangle((left, top, left + tile_width - 1, top + tile_height - 1), outline="#c8c8c8")
            draw.text((left + 6, top + 5), label, fill="#222222", font=font)

            view_left, view_top = left + 6, top + 23
            view_width, view_height = tile_width - 12, tile_height - 29
            scale = min(view_width / image.width, view_height / image.height)
            image_width = max(1, round(image.width * scale))
            image_height = max(1, round(image.height * scale))
            x = view_left + (view_width - image_width) // 2
            y = view_top + (view_height - image_height) // 2
            thumbnail = image.resize((image_width, image_height), Image.Resampling.LANCZOS)
            try:
                sheet.paste(thumbnail, (x, y))
            finally:
                thumbnail.close()

            for bounds, color in boxes:
                box_left, box_top, box_right, box_bottom = bounds
                rectangle = (
                    x + round(box_left * scale),
                    y + round(box_top * scale),
                    x + round(box_right * scale),
                    y + round(box_bottom * scale),
                )
                draw.rectangle(rectangle, outline=color, width=2)

        buffer = io.BytesIO()
        sheet.save(buffer, format="JPEG", quality=80, optimize=True)
        return buffer.getvalue()
    finally:
        sheet.close()
        for _, image, _ in tiles:
            image.close()


def create_contact_sheet(
    source: Image.Image,
    variants: Sequence[Variant],
    outputs: Sequence[SidecarOutput],
    files: Mapping[str, bytes],
) -> bytes | None:
    raster_outputs = [output for output in outputs if output.format in {"jpg", "webp"}]
    if not raster_outputs:
        return None

    crop_boxes = [
        (box, _RGB_CROP_COLORS[index % len(_RGB_CROP_COLORS)])
        for index, variant in enumerate(variants)
        if (box := crop_box(source.width, source.height, variant.options)) is not None
    ]
    tiles: list[tuple[str, Image.Image, Sequence[tuple[tuple[int, int, int, int], tuple[int, int, int]]]]] = [
        ("Original", source.copy(), crop_boxes)
    ]
    try:
        for variant_index, variant in enumerate(variants):
            output = next((item for item in raster_outputs if item.variant == variant.name), None)
            if output is None:
                continue
            with Image.open(io.BytesIO(files[output.filename])) as image:
                image.load()
                color = _RGB_CROP_COLORS[variant_index % len(_RGB_CROP_COLORS)]
                tiles.append(
                    (
                        f"{variant.name or 'Default'} / {output.format.upper()}",
                        image.convert("RGB"),
                        [((0, 0, image.width, image.height), color)],
                    )
                )
        return _compose_tiles(tiles)
    except BaseException:
        for _, image, _ in tiles:
            image.close()
        raise


def create_overview_sheet(tiles_data: Sequence[tuple[str, bytes]]) -> bytes | None:
    tiles: list[tuple[str, Image.Image, Sequence[tuple[tuple[int, int, int, int], tuple[int, int, int]]]]] = []
    try:
        for label, data in tiles_data:
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                tiles.append((label, image.convert("RGB"), []))
        return _compose_tiles(tiles) if tiles else None
    except BaseException:
        for _, image, _ in tiles:
            image.close()
        raise


def create_overview_thumbnail(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, "white")
    alpha = rgba.getchannel("A")
    try:
        background.paste(rgba, mask=alpha)
        background.thumbnail((220, 160), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        background.save(buffer, format="JPEG", quality=75, optimize=True)
        return buffer.getvalue()
    finally:
        alpha.close()
        rgba.close()
        background.close()


class PreviewPageWriter:
    """Build a self-contained-in-directory, script-free local preview page."""

    def __init__(self) -> None:
        self.directory = self._create_workspace()
        self._sections: list[_PageSection] = []
        self._asset_index = 0
        self._total_bytes = 0
        self._completed = False

    @staticmethod
    def _create_workspace() -> Path:
        preview_root = _preview_root()
        cleanup_expired_previews()
        workspace = preview_root / f"preview-{uuid.uuid4().hex}"
        workspace.mkdir(mode=0o700)
        return workspace

    def __enter__(self) -> PreviewPageWriter:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if not self._completed:
            shutil.rmtree(self.directory)

    def add_section(
        self,
        title: str,
        outputs: Sequence[PreviewOutput],
        warnings: Sequence[str],
        missing_metadata: Sequence[str],
    ) -> None:
        rendered_outputs: list[_PageOutput] = []
        for output in outputs:
            if self._total_bytes + len(output.data) > MAX_PREVIEW_BYTES:
                raise WorkflowError(
                    f"Preview outputs exceed the {MAX_PREVIEW_BYTES // (1024 * 1024)} MiB temporary preview limit; "
                    "reduce the batch or output sizes."
                )
            asset = f"image-{self._asset_index:04d}.{output.format}"
            self._asset_index += 1
            with (self.directory / asset).open("xb") as stream:
                stream.write(output.data)
            self._total_bytes += len(output.data)
            rendered_outputs.append(
                _PageOutput(
                    filename=output.filename,
                    asset=asset,
                    format=output.format,
                    bytes=len(output.data),
                    width=output.width,
                    height=output.height,
                    quality=output.quality,
                )
            )
        self._sections.append(
            _PageSection(
                title=title,
                outputs=tuple(rendered_outputs),
                warnings=tuple(warnings),
                missing_metadata=tuple(missing_metadata),
            )
        )

    def add_error(self, title: str, error: str) -> None:
        self._sections.append(_PageSection(title=title, error=error))

    def finalize(self, open_browser: bool = False) -> tuple[Path, bool, str | None]:
        page = self.directory / "index.html"
        with page.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(self._html())
        self._completed = True

        opened = False
        warning = None
        if open_browser:
            try:
                opened = webbrowser.open(page.as_uri())
            except OSError as exc:
                warning = f"Preview page was created, but the browser could not be opened: {exc}"
            if not opened and warning is None:
                warning = "Preview page was created, but no browser could be opened; use the preview_page path."
        return page, opened, warning

    def _html(self) -> str:
        body: list[str] = []
        for section in self._sections:
            title = html.escape(section.title, quote=True)
            body.append(f"<section><h2>{title}</h2>")
            if section.error is not None:
                body.append(f'<p class="error">{html.escape(section.error, quote=True)}</p></section>')
                continue

            body.append('<div class="outputs">')
            for output in section.outputs:
                filename = html.escape(output.filename, quote=True)
                asset = html.escape(output.asset, quote=True)
                fmt = html.escape(output.format.upper(), quote=True)
                width, height = output.width, output.height
                dimensions = "Unknown" if width is None or height is None else f"{width} x {height}"
                quality = "Not applicable" if output.quality is None else str(output.quality)
                image = f'<img src="{asset}" alt="{filename}" decoding="async">'
                if output.format != "svg":
                    image = f'<a href="{asset}" target="_blank" rel="noopener noreferrer">{image}</a>'
                body.append(
                    "<figure>" + image + f"<figcaption><strong>{filename}</strong>"
                    f"<dl><dt>Format</dt><dd>{fmt}</dd>"
                    f"<dt>Dimensions</dt><dd>{html.escape(dimensions, quote=True)}</dd>"
                    f"<dt>Bytes</dt><dd>{output.bytes}</dd>"
                    f"<dt>Quality</dt><dd>{html.escape(quality, quote=True)}</dd></dl>"
                    "</figcaption></figure>"
                )
            body.append("</div>")

            if section.warnings:
                body.append("<h3>Warnings</h3><ul>")
                body.extend(f"<li>{html.escape(warning, quote=True)}</li>" for warning in section.warnings)
                body.append("</ul>")
            if section.missing_metadata:
                names = ", ".join(html.escape(field, quote=True) for field in section.missing_metadata)
                body.append(f"<p>Missing metadata: {names}</p>")
            body.append("</section>")

        return (
            '<!doctype html>\n<html lang="en">\n<head>\n'
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
            "base-uri 'none'; object-src 'none'; form-action 'none'\">\n"
            "<title>Image preparation preview</title>\n"
            "<style>body{font:16px system-ui,sans-serif;margin:2rem;color:#222}"
            "section{border-top:1px solid #bbb;padding:1rem 0}"
            ".outputs{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:1rem}"
            "figure{margin:0;border:1px solid #ccc;padding:.75rem;min-width:0}"
            "img{display:block;max-width:100%;height:auto;margin:auto}"
            "figcaption{overflow-wrap:anywhere}dl{display:grid;grid-template-columns:auto 1fr;gap:.2rem .8rem}"
            "dt{font-weight:600}dd{margin:0}.error{color:#a00}</style>\n"
            "</head>\n<body>\n<h1>Image preparation preview</h1>\n"
            "<p>Temporary local preview. It is not written to the project.</p>\n"
            + "\n".join(body)
            + "\n</body>\n</html>\n"
        )
