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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import rawpy
from PIL import ExifTags, Image, ImageOps, UnidentifiedImageError
from pydantic import ValidationError

from .access import WriteAccess
from .models import (
    MAX_JOBS,
    MAX_PIXELS,
    MAX_SOURCE_BYTES,
    MAX_VARIANTS,
    REQUIRED_METADATA,
    SCHEMA_URL,
    ImageJob,
    JobDefaults,
    Metadata,
    MetadataUpdate,
    ProcessingOptions,
    RawDevelopment,
    Sidecar,
    SidecarOutput,
    SidecarProcessing,
    SidecarSource,
    StoredMetadata,
    StoredOptions,
    StoredVariant,
    Variant,
    WorkflowError,
)

RAW_DEVELOPMENT = RawDevelopment(
    decoder="rawpy/LibRaw", white_balance="camera_if_available", output_color="sRGB", auto_brightness=True
)
INVENTORY_HEADER = "| Files | Title | Creator | License | Attribution | Source |\n|---|---|---|---|---|---|"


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
    if options.aspect_width is not None and options.aspect_height is not None:
        target_ratio = options.aspect_width / options.aspect_height
        if image.width / image.height > target_ratio:
            width = max(1, round(image.height * target_ratio))
            left = (image.width - width) // 2
            result = image.crop((left, 0, left + width, image.height))
        else:
            height = max(1, round(image.width / target_ratio))
            top = (image.height - height) // 2
            result = image.crop((0, top, image.width, top + height))
    else:
        result = image.copy()
    result.thumbnail((options.max_width, options.max_height), Image.Resampling.LANCZOS)
    mode = "RGBA" if "A" in result.getbands() or "transparency" in result.info else "RGB"
    if result.mode == mode:
        return result
    converted = result.convert(mode)
    result.close()
    return converted


def _encode(image: Image.Image, fmt: str, options: ProcessingOptions) -> tuple[bytes, int]:
    if fmt == "jpg" and image.mode == "RGBA":
        output = Image.new("RGB", image.size, options.jpeg_background)
        output.paste(image, mask=image.getchannel("A"))
    else:
        output = image
    try:
        qualities = list(range(options.quality, 39, -5))
        if qualities[-1] != 40:
            qualities.append(40)
        data, quality = b"", options.quality
        for quality in qualities:
            buffer = io.BytesIO()
            if fmt == "jpg":
                output.save(buffer, format="JPEG", quality=quality, optimize=True)
            else:
                output.save(buffer, format="WEBP", quality=quality, method=6)
            data = buffer.getvalue()
            if options.max_bytes is None or len(data) <= options.max_bytes:
                break
        return data, quality
    finally:
        if output is not image:
            output.close()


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


def _render(source: Path, data: bytes, basename: str, variants: Sequence[Variant]) -> _Rendered:
    is_cr2 = _is_cr2(data, source)
    outputs: list[SidecarOutput] = []
    files: dict[str, bytes] = {}
    messages: list[str] = []
    if is_cr2:
        messages.append("CR2 developed with LibRaw using camera white balance when available.")
    with _open(data, is_cr2) as original:
        if getattr(original, "n_frames", 1) > 1:
            messages.append("Only the first frame of the animated source was processed.")
        oriented = ImageOps.exif_transpose(original)
        try:
            for variant in variants:
                options = variant.options
                stem = basename if variant.name is None else f"{basename}-{variant.name}"
                image = _resize(oriented, options)
                try:
                    for fmt in options.formats:
                        encoded, quality = _encode(image, fmt, options)
                        filename = f"{stem}.{fmt}"
                        files[filename] = encoded
                        outputs.append(
                            SidecarOutput(
                                filename=filename,
                                variant=variant.name,
                                format=fmt,
                                width=image.width,
                                height=image.height,
                                bytes=len(encoded),
                                quality=quality,
                            )
                        )
                        if options.max_bytes is not None and len(encoded) > options.max_bytes:
                            messages.append(f"{filename}: size limit not reached at minimum quality.")
                    if image.mode == "RGBA" and "jpg" in options.formats:
                        messages.append(f"{stem}.jpg: transparency was replaced with {options.jpeg_background}.")
                finally:
                    image.close()
        finally:
            oriented.close()
    return _Rendered(outputs, files, messages, is_cr2)


def _stored_variants(variants: Sequence[Variant]) -> list[StoredVariant]:
    return [
        StoredVariant(name=variant.name, options=StoredOptions(**variant.options.model_dump())) for variant in variants
    ]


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
    copy_original: bool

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
        copy_original=copy_original,
    )
    targets = plan.targets()
    if len(set(targets)) != len(targets):
        raise WorkflowError("Two outputs would have the same filename.")
    existing = [path.name for path in targets if path.exists() or path.is_symlink()]
    if existing:
        raise WorkflowError(f"Output files already exist: {', '.join(existing)}; no files were written.")
    if source in targets:
        raise WorkflowError("An output path refers to the source file.")
    return plan


def _execute(plan: _Plan, data: bytes, dry_run: bool) -> dict[str, Any]:
    rendered = _render(plan.source, data, plan.basename, plan.variants)
    original = plan.original_path
    sidecar = Sidecar(
        schema_version=1,
        source=SidecarSource(filename=plan.source.name, sha256=hashlib.sha256(data).hexdigest()),
        metadata=StoredMetadata(**plan.metadata.model_dump()),
        processing=SidecarProcessing(copy_original=plan.copy_original, variants=_stored_variants(plan.variants)),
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
    return {
        "dry_run": dry_run,
        "output_directory": str(plan.output_dir),
        "outputs": [output.model_dump() for output in rendered.outputs],
        "sidecar": str(plan.sidecar_path),
        "original_copy": str(original) if original is not None else None,
        "warnings": rendered.warnings,
        "missing_metadata": _missing(plan.metadata),
    }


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
) -> dict[str, Any]:
    plan = _plan(source_path, output_dir, basename, metadata, options, variants, copy_original, sidecar_dir, access)
    return _execute(plan, _read_source(plan.source), dry_run)


def _partial(metadata: MetadataUpdate | None) -> dict[str, str]:
    return metadata.model_dump(exclude_none=True) if metadata is not None else {}


def process_batch(
    jobs: Sequence[ImageJob],
    defaults: JobDefaults | None = None,
    dry_run: bool = False,
    access: WriteAccess | None = None,
) -> dict[str, Any]:
    """Check all jobs before writing anything, then process each job independently."""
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
            "dry_run": dry_run,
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
    for index, plan in enumerate(plans):
        assert plan is not None
        try:
            results.append(
                {"index": index, "basename": plan.basename, "status": "ok"}
                | _execute(plan, _read_source(plan.source), dry_run)
            )
        except (WorkflowError, OSError, ValueError) as exc:
            results.append({"index": index, "basename": plan.basename, "status": "error", "error": str(exc)})
    failed = any(result["status"] == "error" for result in results)
    return {"dry_run": dry_run, "status": "partial" if failed else "completed", "jobs": results}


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
    return {
        "dry_run": dry_run,
        "sidecar": str(path),
        "changed_fields": changed,
        "metadata": merged.model_dump(),
        "missing_metadata": _missing(merged),
    }


def reprocess_image(
    sidecar_path: str,
    output_dir: str | None = None,
    source_path: str | None = None,
    options: ProcessingOptions | None = None,
    variants: Sequence[Variant] | None = None,
    dry_run: bool = False,
    access: WriteAccess | None = None,
) -> dict[str, Any]:
    """Regenerate the images of a sidecar from its verified original, replacing only its own outputs."""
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

    rendered = _render(source, data, basename, new_variants)
    messages = rendered.warnings + messages
    updated = sidecar.model_copy(
        update={
            "schema_uri": SCHEMA_URL,
            "processing": sidecar.processing.model_copy(update={"variants": _stored_variants(new_variants)}),
            "outputs": rendered.outputs,
            "raw_development": RAW_DEVELOPMENT if rendered.is_raw else None,
        }
    )
    deleted = [name for name in present if name not in new_names]
    if not dry_run:
        files = {destination / name: blob for name, blob in rendered.files.items()}
        files[path] = updated.to_json()
        _commit(files, [destination / name for name in deleted])
    return {
        "dry_run": dry_run,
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


def inventory_entry(sidecar_path: str) -> dict[str, Any]:
    path, sidecar = _load_sidecar(sidecar_path)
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
