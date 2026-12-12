"""Image decoding, conversion and sidecar handling."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import uuid
import warnings
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import rawpy
from PIL import ExifTags, Image, ImageCms, ImageOps, UnidentifiedImageError
from pydantic import ValidationError

from .access import WriteAccess
from .color import apply_color_adjustment
from .models import (
    MAX_JOBS,
    MAX_PIXELS,
    MAX_SOURCE_BYTES,
    MAX_VARIANTS,
    REQUIRED_METADATA,
    SCHEMA_URL,
    ColorAdjustment,
    ColorAdjustmentOverride,
    ImageJob,
    JobDefaults,
    Metadata,
    MetadataUpdate,
    ProcessingOptions,
    RasterSidecarOutput,
    RawDevelopment,
    Sidecar,
    SidecarOutput,
    SidecarProcessing,
    SidecarSource,
    StoredMetadata,
    StoredOptions,
    StoredVariant,
    SVGSidecarOutput,
    Variant,
    WorkflowError,
)
from .preview import (
    PreviewOutput,
    PreviewPageWriter,
    cleanup_expired_previews,
    create_contact_sheet,
    create_overview_sheet,
    create_overview_thumbnail,
    crop_box,
)

RAW_DEVELOPMENT = RawDevelopment(
    decoder="rawpy/LibRaw", white_balance="camera_if_available", output_color="sRGB", auto_brightness=True
)
INVENTORY_HEADER = "| Files | Title | Creator | License | Attribution | Source |\n|---|---|---|---|---|---|"
CREDIT_FIELDS = ("creator", "license", "license_url", "attribution", "source_url")
SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
SRGB_ICC = SRGB_PROFILE.tobytes()
ICC_MODES = {"RGB": ("RGB", "RGBA", "P"), "GRAY": ("L", "LA"), "CMYK": ("CMYK",)}
ICC_INPUT_MODE = {"RGB": "RGB", "GRAY": "L", "CMYK": "CMYK"}


# Reading sources


def _source(path: str) -> Path:
    source = Path(path)
    if not source.is_absolute():
        raise WorkflowError("Source path must be absolute.")
    source = source.resolve(strict=True)
    if not source.is_file():
        raise WorkflowError("Source must be a regular file.")
    if source.stat().st_size > MAX_SOURCE_BYTES:
        raise WorkflowError("Source exceeds the 100 MiB limit.")
    return source


def _read_source(source: Path) -> bytes:
    with source.open("rb") as stream:
        data = stream.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise WorkflowError("Source exceeds the 100 MiB limit.")
    return data


def _is_cr2(data: bytes, source: Path) -> bool:
    return source.suffix.lower() == ".cr2" or (data[:4] in (b"II*\x00", b"MM\x00*") and data[8:10] == b"CR")


def _is_svg(source: Path) -> bool:
    return source.suffix.lower() == ".svg"


def _open_cr2(data: bytes) -> Image.Image:
    try:
        with rawpy.imread(io.BytesIO(data)) as raw:
            sizes = raw.sizes
            if sizes.raw_width * sizes.raw_height > MAX_PIXELS:
                raise WorkflowError("Image exceeds the 60 megapixel limit.")
            rgb = raw.postprocess(use_camera_wb=True, output_color=rawpy.ColorSpace.sRGB)
            if rgb.shape[0] * rgb.shape[1] > MAX_PIXELS:
                raise WorkflowError("Image exceeds the 60 megapixel limit.")
            image = Image.fromarray(rgb)
            image.format = "CR2"
            return image
    except (rawpy.LibRawError, rawpy.NotSupportedError, OSError) as exc:
        raise WorkflowError(f"Unable to develop CR2 image: {exc}") from exc


def _open(data: bytes, is_cr2: bool = False) -> Image.Image:
    if is_cr2:
        return _open_cr2(data)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data))
            if image.width * image.height > MAX_PIXELS:
                image.close()
                raise WorkflowError("Image exceeds the 60 megapixel limit.")
            image.load()
            return image
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise WorkflowError(f"Unable to read image: {exc}") from exc


def _probe(source: Path) -> None:
    """Cheap readability check that does not decode pixel data."""
    if _is_svg(source):
        if source.stat().st_size == 0:
            raise WorkflowError("SVG source is empty.")
        return
    with source.open("rb") as stream:
        header = stream.read(16)
    if _is_cr2(header, source):
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise WorkflowError("Image exceeds the 60 megapixel limit.")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise WorkflowError(f"Unable to read image: {exc}") from exc


def _exif_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip("\x00 ")[:2000]
    return str(value).strip("\x00 ")[:2000]


def _exif_suggestions(exif: Image.Exif) -> dict[str, str]:
    date_taken = exif.get(36867)
    if date_taken is None and ExifTags.IFD.Exif in exif:
        date_taken = exif.get_ifd(ExifTags.IFD.Exif).get(36867)
    return {
        "creator": _exif_text(exif[315]) if 315 in exif else "",
        "copyright": _exif_text(exif[33432]) if 33432 in exif else "",
        "date_taken": _exif_text(date_taken) if date_taken is not None else "",
    }


def inspect_image(source_path: str) -> dict[str, Any]:
    source = _source(source_path)
    if _is_svg(source):
        if source.stat().st_size == 0:
            raise WorkflowError("SVG source is empty.")
        return {
            "filename": source.name,
            "format": "SVG",
            "width": None,
            "height": None,
            "has_transparency": None,
            "frames": None,
            "exif_suggestions": {"creator": "", "copyright": "", "date_taken": ""},
            "note": (
                "SVG content is not parsed or sanitized; scripts and external references, if present, remain unchanged."
            ),
        }
    data = _read_source(source)
    is_cr2 = _is_cr2(data, source)
    with _open(data, is_cr2) as image:
        note = "EXIF values are unverified suggestions; do not infer a license."
        if is_cr2:
            try:
                with Image.open(io.BytesIO(data)) as header:
                    suggestions = _exif_suggestions(header.getexif())
            except (UnidentifiedImageError, OSError, ValueError, SyntaxError, TypeError) as exc:
                suggestions = _exif_suggestions(Image.Exif())
                note += f" CR2 EXIF metadata could not be read: {exc}"
        else:
            suggestions = _exif_suggestions(image.getexif())
        oriented = ImageOps.exif_transpose(image)
        try:
            return {
                "filename": source.name,
                "format": image.format,
                "width": oriented.width,
                "height": oriented.height,
                "has_transparency": "A" in image.getbands() or "transparency" in image.info,
                "frames": getattr(image, "n_frames", 1),
                "exif_suggestions": suggestions,
                "note": note,
            }
        finally:
            oriented.close()


# Conversion


def _name(value: str, label: str = "Output basename") -> str:
    if not value or value != value.strip() or value.endswith("."):
        raise WorkflowError(f"{label} must not be empty or end with a space or dot.")
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', value) or value in {".", ".."}:
        raise WorkflowError(f"{label} contains an invalid filename character.")
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", value, re.I):
        raise WorkflowError(f"{label} is reserved on Windows.")
    if len(value) > 200:
        raise WorkflowError(f"{label} is too long.")
    return value


def _resize(image: Image.Image, options: ProcessingOptions) -> Image.Image:
    bounds = crop_box(image.width, image.height, options)
    result = image.crop(bounds) if bounds is not None else image.copy()
    result.thumbnail((options.max_width, options.max_height), Image.Resampling.LANCZOS)
    mode = "RGBA" if "A" in result.getbands() or "transparency" in result.info else "RGB"
    if result.mode == mode:
        return result
    converted = result.convert(mode)
    result.close()
    return converted


def _to_srgb(image: Image.Image, icc: bytes | None) -> tuple[Image.Image, bytes | None, str | None]:
    """Convert an image with an embedded ICC profile to sRGB; return the image, output profile and a warning."""
    if not icc:
        return image, None, None
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        space = str(getattr(profile.profile, "xcolor_space", "")).strip()
        if space not in ICC_MODES or image.mode not in ICC_MODES[space]:
            return image, None, f"Embedded {space or 'unknown'} color profile does not match the image; ignored it."
        alpha = None
        if "A" in image.getbands() or "transparency" in image.info:
            alpha = image.convert("RGBA").getchannel("A")
        base = image if image.mode == ICC_INPUT_MODE[space] else image.convert(ICC_INPUT_MODE[space])
        converted = ImageCms.profileToProfile(base, profile, SRGB_PROFILE, outputMode="RGB")
        if converted is None:
            raise ImageCms.PyCMSError("conversion returned no image")
        if alpha is not None:
            converted.putalpha(alpha)
        return converted, SRGB_ICC, None
    except (ImageCms.PyCMSError, OSError, ValueError) as exc:
        return image, None, f"Embedded color profile could not be applied and was ignored: {exc}"


def _xml(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _credit_metadata(metadata: Metadata) -> dict[str, bytes]:
    """Build EXIF and XMP save parameters from verified credit fields; never includes GPS or camera data."""
    creator, license_name, license_url = metadata.creator, metadata.license, metadata.license_url
    attribution, source_url = metadata.attribution, metadata.source_url
    rights = attribution or license_name
    if not (creator or rights or license_url or source_url):
        return {}
    exif = Image.Exif()
    if creator and creator.isascii():
        exif[ExifTags.Base.Artist] = creator
    if rights and rights.isascii():
        exif[ExifTags.Base.Copyright] = rights

    def alt(tag: str, value: str) -> str:
        return f'<{tag}><rdf:Alt><rdf:li xml:lang="x-default">{_xml(value)}</rdf:li></rdf:Alt></{tag}>'

    properties = []
    if creator:
        properties.append(f"<dc:creator><rdf:Seq><rdf:li>{_xml(creator)}</rdf:li></rdf:Seq></dc:creator>")
    if rights:
        properties.append(alt("dc:rights", rights))
    if license_name:
        properties.append(alt("xmpRights:UsageTerms", license_name))
    if license_url:
        properties.append(f"<xmpRights:WebStatement>{_xml(license_url)}</xmpRights:WebStatement>")
    if attribution:
        properties.append(f"<photoshop:Credit>{_xml(attribution)}</photoshop:Credit>")
    if source_url:
        properties.append(f"<dc:source>{_xml(source_url)}</dc:source>")
    xmp = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:xmpRights="http://ns.adobe.com/xap/1.0/rights/"'
        ' xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">'
        + "".join(properties)
        + '</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="r"?>'
    )
    result = {"xmp": xmp.encode("utf-8")}
    if len(exif):
        result["exif"] = exif.tobytes()
    return result


def _encode(
    image: Image.Image, fmt: str, options: ProcessingOptions, embedded: dict[str, bytes] | None = None
) -> tuple[bytes, int]:
    if fmt == "jpg" and image.mode == "RGBA":
        output = Image.new("RGB", image.size, options.jpeg_background)
        output.paste(image, mask=image.getchannel("A"))
    else:
        output = image
    extra = embedded or {}
    try:
        qualities = list(range(options.quality, options.min_quality - 1, -5))
        if qualities[-1] != options.min_quality:
            qualities.append(options.min_quality)
        data, quality = b"", options.quality
        for quality in qualities:
            buffer = io.BytesIO()
            if fmt == "jpg":
                output.save(buffer, format="JPEG", quality=quality, optimize=True, **extra)
            elif fmt == "webp":
                output.save(buffer, format="WEBP", quality=quality, method=6, **extra)
            else:
                raise WorkflowError(f"Unsupported raster format: {fmt}.")
            data = buffer.getvalue()
            if options.max_bytes is None or len(data) <= options.max_bytes:
                break
        return data, quality
    finally:
        if output is not image:
            output.close()


def _encode_with_limits(
    image: Image.Image, fmt: str, options: ProcessingOptions, embedded: dict[str, bytes] | None = None
) -> tuple[bytes, int, int, int]:
    data, quality = _encode(image, fmt, options, embedded)
    width, height = image.size
    if (
        options.max_bytes is None
        or len(data) <= options.max_bytes
        or not options.downscale_to_max_bytes
        or options.min_scale == 1
    ):
        return data, quality, width, height

    scale = 1.0
    while scale > options.min_scale:
        scale = max(options.min_scale, scale * 0.9)
        scaled_width = max(1, round(image.width * scale))
        scaled_height = max(1, round(image.height * scale))
        if (scaled_width, scaled_height) == (width, height):
            continue
        candidate = image.resize((scaled_width, scaled_height), Image.Resampling.LANCZOS)
        try:
            candidate_data, candidate_quality = _encode(candidate, fmt, options, embedded)
        finally:
            candidate.close()
        data, quality, width, height = candidate_data, candidate_quality, scaled_width, scaled_height
        if len(data) <= options.max_bytes:
            break
    return data, quality, width, height


def _variants(options: ProcessingOptions | None, variants: Sequence[Variant] | None) -> list[Variant]:
    if variants is None:
        return [Variant(options=options or ProcessingOptions())]
    if options is not None:
        raise WorkflowError("Pass either options or variants, not both.")
    if not 1 <= len(variants) <= MAX_VARIANTS:
        raise WorkflowError(f"Between 1 and {MAX_VARIANTS} variants are required.")
    names = [variant.name for variant in variants]
    if len(set(names)) != len(names):
        raise WorkflowError("Variant names must be unique, and at most one variant may be unnamed.")
    return list(variants)


def _output_names(basename: str, variants: Sequence[Variant]) -> list[str]:
    names = []
    for variant in variants:
        stem = basename if variant.name is None else _name(f"{basename}-{variant.name}")
        names.extend(f"{stem}.{fmt}" for fmt in variant.options.formats)
    return names


@dataclass
class _Rendered:
    outputs: list[SidecarOutput]
    files: dict[str, bytes]
    warnings: list[str]
    is_raw: bool
    preview_image: bytes | None = None


def _render(
    source: Path,
    data: bytes,
    basename: str,
    variants: Sequence[Variant],
    credits: dict[str, bytes] | None = None,
    include_preview: bool = False,
    color_adjustment: ColorAdjustment | None = None,
) -> _Rendered:
    defaults = ColorAdjustment() if color_adjustment is None else color_adjustment
    if _is_svg(source):
        if not data:
            raise WorkflowError("SVG source is empty.")
        if any(variant.options.formats != ["svg"] for variant in variants):
            raise WorkflowError("SVG sources require formats=['svg']; the source is copied unchanged.")
        if any(
            not _effective_color_adjustment(defaults, variant.options.color_adjustment).is_neutral
            for variant in variants
        ):
            raise WorkflowError("Color adjustments are not supported for SVG outputs; use neutral values.")
        outputs: list[SidecarOutput] = []
        files: dict[str, bytes] = {}
        messages = [
            "SVG copied unchanged; raster sizing, cropping, compression and color management are not applied. "
            "It is not sanitized, so scripts and external references, if present, remain in the output."
        ]
        if credits is not None:
            messages.append("Embedded credits are not added to SVG; use the JSON sidecar metadata.")
        for variant in variants:
            stem = basename if variant.name is None else f"{basename}-{variant.name}"
            filename = f"{stem}.svg"
            files[filename] = data
            outputs.append(SVGSidecarOutput(filename=filename, variant=variant.name, format="svg", bytes=len(data)))
        return _Rendered(outputs, files, messages, False)

    if any("svg" in variant.options.formats for variant in variants):
        raise WorkflowError("SVG output is supported only when the source file has an .svg extension.")

    is_cr2 = _is_cr2(data, source)
    outputs: list[SidecarOutput] = []
    files: dict[str, bytes] = {}
    messages: list[str] = []
    if is_cr2:
        messages.append("CR2 developed with LibRaw using camera white balance when available.")
    with _open(data, is_cr2) as original:
        if getattr(original, "n_frames", 1) > 1:
            messages.append("Only the first frame of the animated source was processed.")
        icc = original.info.get("icc_profile")
        transposed = ImageOps.exif_transpose(original)
        oriented, output_icc, color_warning = _to_srgb(transposed, icc)
        if oriented is not transposed:
            transposed.close()
        if color_warning:
            messages.append(color_warning)
        embedded = dict(credits or {})
        if output_icc:
            embedded["icc_profile"] = output_icc
        try:
            for variant in variants:
                options = variant.options
                stem = basename if variant.name is None else f"{basename}-{variant.name}"
                resized = _resize(oriented, options)
                try:
                    image = apply_color_adjustment(
                        resized, _effective_color_adjustment(defaults, options.color_adjustment)
                    )
                    try:
                        for fmt in options.formats:
                            if fmt == "svg":
                                raise WorkflowError(
                                    "SVG output is supported only when the source file has an .svg extension."
                                )
                            encoded, quality, width, height = _encode_with_limits(image, fmt, options, embedded)
                            filename = f"{stem}.{fmt}"
                            files[filename] = encoded
                            outputs.append(
                                RasterSidecarOutput(
                                    filename=filename,
                                    variant=variant.name,
                                    format=fmt,
                                    width=width,
                                    height=height,
                                    bytes=len(encoded),
                                    quality=quality,
                                )
                            )
                            if options.max_bytes is not None and len(encoded) > options.max_bytes:
                                suffix = " and minimum scale" if options.downscale_to_max_bytes else ""
                                messages.append(f"{filename}: size limit not reached at minimum quality{suffix}.")
                        if image.mode == "RGBA" and "jpg" in options.formats:
                            messages.append(f"{stem}.jpg: transparency was replaced with {options.jpeg_background}.")
                    finally:
                        image.close()
                finally:
                    resized.close()
            contact_sheet = create_contact_sheet(oriented, variants, outputs, files) if include_preview else None
        finally:
            oriented.close()
    return _Rendered(outputs, files, messages, is_cr2, contact_sheet)


def _stored_variants(variants: Sequence[Variant]) -> list[StoredVariant]:
    stored = []
    for variant in variants:
        options = variant.options.model_dump()
        if variant.options.color_adjustment is None:
            options.pop("color_adjustment", None)
        else:
            options["color_adjustment"] = variant.options.color_adjustment.model_dump(exclude_none=True)
        stored.append(StoredVariant(name=variant.name, options=StoredOptions(**options)))
    return stored


def _missing(metadata: Metadata) -> list[str]:
    return [field for field in REQUIRED_METADATA if not getattr(metadata, field)]


# Writing


def _write_new(files: dict[Path, bytes]) -> None:
    """Create files that must not exist yet; remove already created files on failure."""
    created: list[Path] = []
    try:
        for directory in dict.fromkeys(path.parent for path in files):
            directory.mkdir(parents=True, exist_ok=True)
        for path, data in files.items():
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise


def _commit(files: dict[Path, bytes], deletes: Sequence[Path] = ()) -> None:
    """Replace or create files and delete others as one unit; restore the previous state on failure."""
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    temporary: dict[Path, Path] = {}
    backups: dict[Path, Path] = {}
    installed: list[Path] = []
    try:
        for target, data in files.items():
            temp = target.with_name(f".{target.name}.{token}.tmp")
            with temp.open("xb") as stream:
                temporary[target] = temp
                stream.write(data)
        for target in [*files, *deletes]:
            if target.exists():
                backup = target.with_name(f".{target.name}.{token}.bak")
                os.replace(target, backup)
                backups[target] = backup
            if target in temporary:
                os.replace(temporary[target], target)
                del temporary[target]
                installed.append(target)
    except BaseException:
        for target in reversed(installed):
            target.unlink(missing_ok=True)
        for target, backup in backups.items():
            os.replace(backup, target)
        for temp in temporary.values():
            temp.unlink(missing_ok=True)
        raise
    for backup in backups.values():
        backup.unlink(missing_ok=True)


# Preparing new images


def _directory(value: str, label: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise WorkflowError(f"{label} must be absolute.")
    return path.resolve()


@dataclass
class _Plan:
    source: Path
    basename: str
    output_dir: Path
    sidecar_dir: Path
    metadata: Metadata
    variants: list[Variant]
    color_adjustment: ColorAdjustment
    copy_original: bool
    embed_credits: bool = False

    @property
    def sidecar_path(self) -> Path:
        return self.sidecar_dir / f"{self.basename}.json"

    @property
    def original_path(self) -> Path | None:
        if not self.copy_original:
            return None
        return self.sidecar_dir / f"{self.basename}.original{self.source.suffix.lower()}"

    def targets(self) -> list[Path]:
        paths = [self.output_dir / name for name in _output_names(self.basename, self.variants)]
        paths.append(self.sidecar_path)
        if self.original_path is not None:
            paths.append(self.original_path)
        return paths


def _plan(
    source_path: str,
    output_dir: str,
    basename: str,
    metadata: Metadata | None,
    options: ProcessingOptions | None,
    variants: Sequence[Variant] | None,
    copy_original: bool,
    sidecar_dir: str | None,
    access: WriteAccess | None,
    embed_credits: bool = False,
    color_adjustment: ColorAdjustment | None = None,
) -> _Plan:
    source = _source(source_path)
    destination = _directory(output_dir, "Output directory")
    private = destination if sidecar_dir is None else _directory(sidecar_dir, "Sidecar directory")
    if access is not None:
        access.check(destination)
        access.check(private)
    plan = _Plan(
        source=source,
        basename=_name(basename),
        output_dir=destination,
        sidecar_dir=private,
        metadata=metadata or Metadata(),
        variants=_variants(options, variants),
        color_adjustment=ColorAdjustment() if color_adjustment is None else color_adjustment,
        copy_original=copy_original,
        embed_credits=embed_credits,
    )
    for variant in plan.variants:
        if _is_svg(source) and variant.options.formats != ["svg"]:
            raise WorkflowError("SVG sources require formats=['svg']; the source is copied unchanged.")
        if not _is_svg(source) and "svg" in variant.options.formats:
            raise WorkflowError("SVG output is supported only when the source file has an .svg extension.")
        if (
            "svg" in variant.options.formats
            and not _effective_color_adjustment(plan.color_adjustment, variant.options.color_adjustment).is_neutral
        ):
            raise WorkflowError("Color adjustments are not supported for SVG outputs; use neutral values.")
    targets = plan.targets()
    if len(set(targets)) != len(targets):
        raise WorkflowError("Two outputs would have the same filename.")
    existing = [path.name for path in targets if path.exists() or path.is_symlink()]
    if existing:
        raise WorkflowError(f"Output files already exist: {', '.join(existing)}; no files were written.")
    if source in targets:
        raise WorkflowError("An output path refers to the source file.")
    return plan


def _preview_outputs(rendered: _Rendered) -> list[PreviewOutput]:
    return [
        PreviewOutput(
            filename=output.filename,
            format=output.format,
            data=rendered.files[output.filename],
            width=getattr(output, "width", None),
            height=getattr(output, "height", None),
            quality=getattr(output, "quality", None),
        )
        for output in rendered.outputs
    ]


def _effective_color_adjustment(
    defaults: ColorAdjustment, overrides: ColorAdjustmentOverride | None
) -> ColorAdjustment:
    if overrides is None:
        return defaults
    return defaults.model_copy(update=overrides.model_dump(exclude_none=True))


def _validate_preview_options(preview: bool, open_preview: bool) -> None:
    if open_preview and not preview:
        raise WorkflowError("open requires preview=true.")


def _execute(
    plan: _Plan, data: bytes, dry_run: bool, include_preview: bool = False
) -> tuple[dict[str, Any], _Rendered]:
    credits = _credit_metadata(plan.metadata) if plan.embed_credits else None
    rendered = _render(plan.source, data, plan.basename, plan.variants, credits, include_preview, plan.color_adjustment)
    if plan.embed_credits and not credits and not _is_svg(plan.source):
        rendered.warnings.append("embed_credits is enabled, but no credit fields are set; nothing was embedded.")
    original = plan.original_path
    sidecar = Sidecar(
        schema_version=1,
        source=SidecarSource(filename=plan.source.name, sha256=hashlib.sha256(data).hexdigest()),
        metadata=StoredMetadata(**plan.metadata.model_dump()),
        processing=SidecarProcessing(
            copy_original=plan.copy_original,
            embed_credits=plan.embed_credits and not _is_svg(plan.source),
            color_adjustment=plan.color_adjustment,
            variants=_stored_variants(plan.variants),
        ),
        outputs=rendered.outputs,
        original_copy=original.name if original is not None else None,
        raw_development=RAW_DEVELOPMENT if rendered.is_raw else None,
    )
    files = {plan.output_dir / name: blob for name, blob in rendered.files.items()}
    if original is not None:
        files[original] = data
    files[plan.sidecar_path] = sidecar.to_json()
    if not dry_run:
        _write_new(files)
    result = {
        "dry_run": dry_run,
        "output_directory": str(plan.output_dir),
        "outputs": [output.model_dump() for output in rendered.outputs],
        "sidecar": str(plan.sidecar_path),
        "original_copy": str(original) if original is not None else None,
        "warnings": rendered.warnings,
        "missing_metadata": _missing(plan.metadata),
    }
    return result, rendered


def process_image(
    source_path: str,
    output_dir: str,
    basename: str,
    metadata: Metadata | None = None,
    options: ProcessingOptions | None = None,
    variants: Sequence[Variant] | None = None,
    copy_original: bool = False,
    sidecar_dir: str | None = None,
    dry_run: bool = False,
    access: WriteAccess | None = None,
    embed_credits: bool = False,
    preview: bool = False,
    open_preview: bool = False,
    color_adjustment: ColorAdjustment | None = None,
) -> dict[str, Any]:
    _validate_preview_options(preview, open_preview)
    if preview:
        cleanup_expired_previews()
    plan = _plan(
        source_path,
        output_dir,
        basename,
        metadata,
        options,
        variants,
        copy_original,
        sidecar_dir,
        access,
        embed_credits,
        color_adjustment,
    )
    result, rendered = _execute(plan, _read_source(plan.source), dry_run or preview, include_preview=preview)
    if preview:
        with PreviewPageWriter() as page_writer:
            page_writer.add_section(
                plan.basename,
                _preview_outputs(rendered),
                rendered.warnings,
                result["missing_metadata"],
            )
            page, opened, warning = page_writer.finalize(open_preview)
        result.update({"preview_page": str(page), "preview_opened": opened})
        if warning:
            result["warnings"].append(warning)
        if rendered.preview_image is not None:
            result["_preview_image"] = rendered.preview_image
    return result


def _partial(metadata: MetadataUpdate | None) -> dict[str, str]:
    return metadata.model_dump(exclude_none=True) if metadata is not None else {}


def process_batch(
    jobs: Sequence[ImageJob],
    defaults: JobDefaults | None = None,
    dry_run: bool = False,
    access: WriteAccess | None = None,
    preview: bool = False,
    open_preview: bool = False,
) -> dict[str, Any]:
    """Check all jobs before writing anything, then process each job independently."""
    _validate_preview_options(preview, open_preview)
    if preview:
        cleanup_expired_previews()
    effective_dry_run = dry_run or preview
    if not 1 <= len(jobs) <= MAX_JOBS:
        raise WorkflowError(f"Between 1 and {MAX_JOBS} jobs are required.")
    defaults = defaults or JobDefaults()
    plans: list[_Plan | None] = []
    errors: dict[int, str] = {}
    for index, job in enumerate(jobs):
        try:
            output_dir = job.output_dir or defaults.output_dir
            if output_dir is None:
                raise WorkflowError("output_dir is required in the job or in the defaults.")
            if job.options is not None or job.variants is not None:
                options, variants = job.options, job.variants
            else:
                options, variants = defaults.options, defaults.variants
            plan = _plan(
                job.source_path,
                output_dir,
                job.basename,
                Metadata(**{**_partial(defaults.metadata), **_partial(job.metadata)}),
                options,
                variants,
                defaults.copy_original if job.copy_original is None else job.copy_original,
                job.sidecar_dir if job.sidecar_dir is not None else defaults.sidecar_dir,
                access,
                defaults.embed_credits if job.embed_credits is None else job.embed_credits,
                job.color_adjustment if job.color_adjustment is not None else defaults.color_adjustment,
            )
            _probe(plan.source)
            plans.append(plan)
        except (WorkflowError, OSError, ValueError) as exc:
            plans.append(None)
            errors[index] = str(exc)
    owners: dict[Path, int] = {}
    for index, plan in enumerate(plans):
        for target in plan.targets() if plan is not None else []:
            if target in owners:
                errors.setdefault(index, f"{target.name} is also written by job {owners[target]}.")
            owners.setdefault(target, index)
    if errors:
        return {
            "dry_run": effective_dry_run,
            "status": "precheck_failed",
            "written": False,
            "jobs": [
                {"index": index, "basename": job.basename, "status": "error", "error": errors[index]}
                if index in errors
                else {"index": index, "basename": job.basename, "status": "ok"}
                for index, job in enumerate(jobs)
            ],
        }
    results: list[dict[str, Any]] = []
    overview_tiles: list[tuple[str, bytes]] = []
    writer_context = PreviewPageWriter() if preview else nullcontext(None)
    page: Path | None = None
    opened = False
    preview_warning: str | None = None
    contact_sheet: bytes | None = None
    with writer_context as page_writer:
        for index, plan in enumerate(plans):
            assert plan is not None
            title = f"Job {index + 1}: {plan.basename}"
            try:
                data = _read_source(plan.source)
                result, rendered = _execute(plan, data, effective_dry_run)
            except (WorkflowError, OSError, ValueError) as exc:
                if page_writer is not None:
                    page_writer.add_error(title, str(exc))
                results.append({"index": index, "basename": plan.basename, "status": "error", "error": str(exc)})
                continue
            if page_writer is not None:
                page_writer.add_section(
                    title, _preview_outputs(rendered), rendered.warnings, result["missing_metadata"]
                )
                first_raster = next((output for output in rendered.outputs if output.format in {"jpg", "webp"}), None)
                if first_raster is not None:
                    overview_tiles.append(
                        (f"Job {index + 1}", create_overview_thumbnail(rendered.files[first_raster.filename]))
                    )
            results.append({"index": index, "basename": plan.basename, "status": "ok"} | result)
        if page_writer is not None:
            contact_sheet = create_overview_sheet(overview_tiles)
            page, opened, preview_warning = page_writer.finalize(open_preview)
    failed = any(result["status"] == "error" for result in results)
    response: dict[str, Any] = {
        "dry_run": effective_dry_run,
        "status": "partial" if failed else "completed",
        "jobs": results,
    }
    if page_writer is not None:
        assert page is not None
        response.update({"preview_page": str(page), "preview_opened": opened})
        if preview_warning:
            response["preview_warnings"] = [preview_warning]
        if contact_sheet is not None:
            response["_preview_image"] = contact_sheet
    return response


# Existing sidecars


def _load_sidecar(sidecar_path: str) -> tuple[Path, Sidecar]:
    path = Path(sidecar_path)
    if not path.is_absolute():
        raise WorkflowError("Sidecar path must be absolute.")
    path = path.resolve(strict=True)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"Sidecar is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise WorkflowError("Unsupported or invalid sidecar; only schema_version 1 is supported.")
    try:
        sidecar = Sidecar.model_validate(raw)
    except ValidationError as exc:
        raise WorkflowError(f"Invalid sidecar: {exc}") from exc
    for name in [output.filename for output in sidecar.outputs] + [sidecar.original_copy or "x"]:
        _name(name, "Sidecar filename")
    return path, sidecar


def update_metadata(
    sidecar_path: str, changes: MetadataUpdate, dry_run: bool = False, access: WriteAccess | None = None
) -> dict[str, Any]:
    path, sidecar = _load_sidecar(sidecar_path)
    if access is not None:
        access.check(path)
    updates = changes.model_dump(exclude_none=True)
    changed = sorted(field for field, value in updates.items() if getattr(sidecar.metadata, field) != value)
    merged = sidecar.metadata.model_copy(update=updates)
    if changed and not dry_run:
        _commit({path: sidecar.model_copy(update={"metadata": merged, "schema_uri": SCHEMA_URL}).to_json()})
    messages = []
    if sidecar.processing.embed_credits and set(changed) & set(CREDIT_FIELDS):
        messages.append("Credits embedded in the image files are now outdated; call reprocess_image to update them.")
    return {
        "dry_run": dry_run,
        "sidecar": str(path),
        "changed_fields": changed,
        "metadata": merged.model_dump(),
        "missing_metadata": _missing(merged),
        "warnings": messages,
    }


def reprocess_image(
    sidecar_path: str,
    output_dir: str | None = None,
    source_path: str | None = None,
    options: ProcessingOptions | None = None,
    variants: Sequence[Variant] | None = None,
    dry_run: bool = False,
    access: WriteAccess | None = None,
    embed_credits: bool | None = None,
    preview: bool = False,
    open_preview: bool = False,
    color_adjustment: ColorAdjustment | None = None,
) -> dict[str, Any]:
    """Regenerate the images of a sidecar from its verified original, replacing only its own outputs."""
    _validate_preview_options(preview, open_preview)
    if preview:
        cleanup_expired_previews()
    path, sidecar = _load_sidecar(sidecar_path)
    if path.suffix.lower() != ".json":
        raise WorkflowError("Sidecar filename must end with .json.")
    basename = _name(path.stem)
    destination = path.parent if output_dir is None else _directory(output_dir, "Output directory")
    if access is not None:
        access.check(destination)
        access.check(path)

    messages: list[str] = []
    copy = path.parent / sidecar.original_copy if sidecar.original_copy else None
    if source_path is not None:
        source = _source(source_path)
    elif copy is not None and copy.is_file():
        source = _source(str(copy))
    else:
        raise WorkflowError("No original copy is available next to the sidecar; pass source_path.")
    data = _read_source(source)
    if hashlib.sha256(data).hexdigest() != sidecar.source.sha256:
        raise WorkflowError("The source does not match the SHA-256 recorded in the sidecar; nothing was written.")
    if copy is not None and not copy.is_file():
        messages.append(f"The recorded original copy {copy.name} is missing.")

    if options is None and variants is None:
        new_variants = [
            Variant(
                name=stored.name,
                options=ProcessingOptions(**stored.options.model_dump(exclude=set(stored.options.model_extra or {}))),
            )
            for stored in sidecar.processing.variants
        ]
    else:
        new_variants = _variants(options, variants)
    effective_color_adjustment = sidecar.processing.color_adjustment if color_adjustment is None else color_adjustment
    new_names = _output_names(basename, new_variants)
    old_names = [output.filename for output in sidecar.outputs]
    present = [name for name in old_names if (destination / name).exists()]
    if old_names and not present:
        raise WorkflowError(f"None of the sidecar outputs exist in {destination}; pass the correct output_dir.")
    messages.extend(f"Recorded output {name} was missing." for name in old_names if name not in present)
    if len(set(new_names)) != len(new_names):
        raise WorkflowError("Two outputs would have the same filename.")
    foreign = [
        name
        for name in new_names
        if name not in old_names and ((destination / name).exists() or (destination / name).is_symlink())
    ]
    if foreign:
        raise WorkflowError(
            f"Files not owned by this sidecar already exist: {', '.join(foreign)}; nothing was written."
        )
    if any(destination / name in (source, path) for name in new_names):
        raise WorkflowError("An output path refers to the source or the sidecar.")

    requested_embed = sidecar.processing.embed_credits if embed_credits is None else embed_credits
    embed = requested_embed and not _is_svg(source)
    credits = _credit_metadata(sidecar.metadata) if embed else None
    rendered = _render(
        source,
        data,
        basename,
        new_variants,
        credits,
        include_preview=preview,
        color_adjustment=effective_color_adjustment,
    )
    messages = rendered.warnings + messages
    if requested_embed and not embed:
        messages.append("Embedded credits are not added to SVG; use the JSON sidecar metadata.")
    if embed and not credits:
        messages.append("embed_credits is enabled, but no credit fields are set; nothing was embedded.")
    updated = sidecar.model_copy(
        update={
            "schema_uri": SCHEMA_URL,
            "processing": sidecar.processing.model_copy(
                update={
                    "variants": _stored_variants(new_variants),
                    "embed_credits": embed,
                    "color_adjustment": effective_color_adjustment,
                }
            ),
            "outputs": rendered.outputs,
            "raw_development": RAW_DEVELOPMENT if rendered.is_raw else None,
        }
    )
    deleted = [name for name in present if name not in new_names]
    effective_dry_run = dry_run or preview
    if not effective_dry_run:
        files = {destination / name: blob for name, blob in rendered.files.items()}
        files[path] = updated.to_json()
        _commit(files, [destination / name for name in deleted])
    result: dict[str, Any] = {
        "dry_run": effective_dry_run,
        "output_directory": str(destination),
        "sidecar": str(path),
        "source": str(source),
        "outputs": [output.model_dump() for output in rendered.outputs],
        "replaced": [name for name in new_names if name in present],
        "created": [name for name in new_names if name not in present],
        "deleted": deleted,
        "warnings": messages,
        "missing_metadata": _missing(sidecar.metadata),
    }
    if preview:
        with PreviewPageWriter() as page_writer:
            page_writer.add_section(
                basename,
                _preview_outputs(rendered),
                messages,
                result["missing_metadata"],
            )
            page, opened, warning = page_writer.finalize(open_preview)
        result.update({"preview_page": str(page), "preview_opened": opened})
        if warning:
            result["warnings"].append(warning)
        if rendered.preview_image is not None:
            result["_preview_image"] = rendered.preview_image
    return result


def _inventory_entry_for_sidecar(path: Path) -> dict[str, Any]:
    path, sidecar = _load_sidecar(str(path))
    metadata = sidecar.metadata

    def cell(value: str) -> str:
        return value.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")

    files = [output.filename for output in sidecar.outputs]
    values = [", ".join(files), metadata.title, metadata.creator, metadata.license, metadata.attribution]
    values.append(metadata.source_url)
    return {
        "sidecar": str(path),
        "entry": {
            "files": files,
            **{
                field: getattr(metadata, field)
                for field in ("title", "creator", "license", "license_url", "attribution", "source_url", "caption")
            },
        },
        "missing_metadata": _missing(metadata),
        "markdown_header": INVENTORY_HEADER,
        "markdown_row": "| " + " | ".join(cell(value) for value in values) + " |",
    }


def inventory_entry(sidecar_path: str) -> dict[str, Any]:
    path = Path(sidecar_path)
    if not path.is_absolute():
        raise WorkflowError("Sidecar path must be absolute.")
    path = path.resolve(strict=True)
    if not path.is_dir():
        return _inventory_entry_for_sidecar(path)

    entries = [
        _inventory_entry_for_sidecar(sidecar)
        for sidecar in sorted(path.glob("*.json"), key=lambda item: item.name.casefold())
    ]
    rows = [entry["markdown_row"] for entry in entries]
    return {
        "directory": str(path),
        "count": len(entries),
        "entries": entries,
        "markdown_header": INVENTORY_HEADER,
        "markdown_rows": rows,
        "markdown_table": "\n".join([INVENTORY_HEADER, *rows]),
    }
