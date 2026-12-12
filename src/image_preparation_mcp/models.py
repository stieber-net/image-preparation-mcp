"""Tool input models and the sidecar file format."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_SOURCE_BYTES = 100 * 1024 * 1024
MAX_PIXELS = 60_000_000
MAX_VARIANTS = 10
MAX_JOBS = 50
SCHEMA_VERSION = 1
SCHEMA_URL = "https://raw.githubusercontent.com/stieber-net/image-preparation-mcp/main/schema/sidecar-v1.json"
REQUIRED_METADATA = ("creator", "license", "attribution")
VARIANT_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,39}$"

ImageFormat = Literal["jpg", "webp", "svg"]


class WorkflowError(ValueError):
    """An expected, user-facing processing error."""


class Metadata(BaseModel):
    """Descriptive and rights metadata of an image. Unknown values stay empty."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=2000)
    description: str = Field(default="", max_length=4000)
    alt: str = Field(default="", max_length=2000, description="Alternative text; may be empty for decorative images.")
    caption: str = Field(default="", max_length=2000, description="Visible caption.")
    creator: str = Field(default="", max_length=2000)
    source_url: str = Field(default="", max_length=2000)
    license: str = Field(default="", max_length=2000)
    license_url: str = Field(default="", max_length=2000)
    attribution: str = Field(default="", max_length=4000, description="Required credit text.")
    notes: str = Field(default="", max_length=4000)


class MetadataUpdate(BaseModel):
    """Partial metadata: omitted or null fields stay unchanged, an empty string clears a field."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=2000)
    description: str | None = Field(default=None, max_length=4000)
    alt: str | None = Field(default=None, max_length=2000)
    caption: str | None = Field(default=None, max_length=2000)
    creator: str | None = Field(default=None, max_length=2000)
    source_url: str | None = Field(default=None, max_length=2000)
    license: str | None = Field(default=None, max_length=2000)
    license_url: str | None = Field(default=None, max_length=2000)
    attribution: str | None = Field(default=None, max_length=4000)
    notes: str | None = Field(default=None, max_length=4000)


class Crop(BaseModel):
    """Normalized rectangle in the EXIF-oriented source image."""

    model_config = ConfigDict(extra="forbid")

    left: float = Field(ge=0, le=1)
    top: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def _check_bounds(self) -> Crop:
        if self.left + self.width > 1 or self.top + self.height > 1:
            raise ValueError("The crop rectangle must fit within the source image.")
        return self


class ColorAdjustment(BaseModel):
    """Image-wide color defaults. Temperature and tint are creative sRGB adjustments, not Kelvin values."""

    model_config = ConfigDict(extra="forbid")

    temperature: int = Field(
        default=0, ge=-100, le=100, description="Cool to warm; 0 leaves the color balance unchanged."
    )
    tint: int = Field(default=0, ge=-100, le=100, description="Green to magenta; 0 leaves the color balance unchanged.")
    saturation: int = Field(default=100, ge=0, le=200, description="Color intensity in percent; 100 is unchanged.")
    brightness: int = Field(default=100, ge=0, le=200, description="Brightness in percent; 100 is unchanged.")
    contrast: int = Field(default=100, ge=0, le=200, description="Contrast in percent; 100 is unchanged.")

    @property
    def is_neutral(self) -> bool:
        return (
            self.temperature == 0
            and self.tint == 0
            and self.saturation == 100
            and self.brightness == 100
            and self.contrast == 100
        )


class ColorAdjustmentOverride(BaseModel):
    """Per-variant partial color settings; omitted values inherit the image-wide defaults."""

    model_config = ConfigDict(extra="forbid")

    temperature: int | None = Field(default=None, ge=-100, le=100)
    tint: int | None = Field(default=None, ge=-100, le=100)
    saturation: int | None = Field(default=None, ge=0, le=200)
    brightness: int | None = Field(default=None, ge=0, le=200)
    contrast: int | None = Field(default=None, ge=0, le=200)


class ProcessingOptions(BaseModel):
    """Output settings of one variant. Images are never upscaled."""

    model_config = ConfigDict(extra="forbid")

    formats: list[ImageFormat] = Field(default_factory=lambda: ["jpg", "webp"], min_length=1, max_length=2)
    max_width: int = Field(default=1600, ge=1, le=20000)
    max_height: int = Field(default=1200, ge=1, le=20000)
    crop: Crop | None = Field(default=None, description="Normalized crop rectangle in the EXIF-oriented source.")
    aspect_width: int | None = Field(
        default=None, ge=1, le=10000, description="With aspect_height: crop centrally to this aspect ratio."
    )
    aspect_height: int | None = Field(default=None, ge=1, le=10000)
    quality: int = Field(default=85, ge=40, le=100, description="Starting quality; lowered to reach max_bytes.")
    min_quality: int = Field(default=40, ge=40, le=100, description="Lowest quality tried before optional downscaling.")
    max_bytes: int | None = Field(default=None, ge=1, le=MAX_SOURCE_BYTES, description="Target size per file.")
    downscale_to_max_bytes: bool = Field(
        default=False, description="Allow dimensions to shrink when max_bytes is still exceeded at min_quality."
    )
    min_scale: float = Field(
        default=0.5, gt=0, le=1, description="Smallest allowed scale when downscaling for max_bytes."
    )
    jpeg_background: str = Field(
        default="#ffffff", pattern=r"^#[0-9a-fA-F]{6}$", description="JPEG background for transparent images."
    )
    color_adjustment: ColorAdjustmentOverride | None = Field(
        default=None, description="Per-variant color overrides; unspecified controls inherit the image-wide defaults."
    )

    @model_validator(mode="after")
    def _check(self) -> ProcessingOptions:
        if len(set(self.formats)) != len(self.formats):
            raise ValueError("Formats must be unique.")
        if "svg" in self.formats and len(self.formats) > 1:
            raise ValueError("SVG cannot be combined with raster output formats.")
        if (self.aspect_width is None) != (self.aspect_height is None):
            raise ValueError("Both aspect_width and aspect_height must be provided together.")
        if self.crop is not None and self.aspect_width is not None:
            raise ValueError("crop cannot be combined with aspect_width/aspect_height.")
        if self.min_quality > self.quality:
            raise ValueError("min_quality cannot be greater than quality.")
        return self


class Variant(BaseModel):
    """One output variant. The unnamed variant is written as <basename>.<ext>, others as <basename>-<name>.<ext>."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, pattern=VARIANT_NAME_PATTERN)
    options: ProcessingOptions = Field(default_factory=ProcessingOptions)


class ImageJob(BaseModel):
    """One image of a batch. Unset fields fall back to the batch defaults."""

    model_config = ConfigDict(extra="forbid")

    source_path: str
    basename: str
    output_dir: str | None = None
    sidecar_dir: str | None = None
    metadata: MetadataUpdate | None = Field(default=None, description="Overrides default metadata field by field.")
    color_adjustment: ColorAdjustment | None = None
    options: ProcessingOptions | None = None
    variants: list[Variant] | None = Field(default=None, min_length=1, max_length=MAX_VARIANTS)
    copy_original: bool | None = None
    embed_credits: bool | None = None


class JobDefaults(BaseModel):
    """Values shared by all jobs of a batch. options and variants are replaced as a whole by job values."""

    model_config = ConfigDict(extra="forbid")

    output_dir: str | None = None
    sidecar_dir: str | None = None
    metadata: MetadataUpdate | None = None
    color_adjustment: ColorAdjustment | None = None
    options: ProcessingOptions | None = None
    variants: list[Variant] | None = Field(default=None, min_length=1, max_length=MAX_VARIANTS)
    copy_original: bool = False
    embed_credits: bool = False


# Sidecar file format. Readers accept unknown fields so that optional additions stay within version 1.


class StoredMetadata(Metadata):
    model_config = ConfigDict(extra="allow")


class StoredOptions(ProcessingOptions):
    model_config = ConfigDict(extra="allow")


class StoredVariant(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = Field(default=None, pattern=VARIANT_NAME_PATTERN)
    options: StoredOptions


class SidecarSource(BaseModel):
    model_config = ConfigDict(extra="allow")

    filename: str = Field(description="Original filename; may be private.")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SidecarProcessing(BaseModel):
    model_config = ConfigDict(extra="allow")

    copy_original: bool = False
    embed_credits: bool = Field(
        default=False, description="Credit metadata is embedded as XMP and, where ASCII-only, EXIF in the outputs."
    )
    color_adjustment: ColorAdjustment = Field(default_factory=ColorAdjustment)
    variants: list[StoredVariant] = Field(min_length=1, max_length=MAX_VARIANTS)


class SidecarOutputBase(BaseModel):
    model_config = ConfigDict(extra="allow")

    filename: str
    variant: str | None = Field(default=None, description="Variant name; null for the unnamed variant.")
    bytes: int = Field(ge=1)


class RasterSidecarOutput(SidecarOutputBase):
    format: Literal["jpg", "webp"]
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    quality: int = Field(ge=1, le=100)


class SVGSidecarOutput(SidecarOutputBase):
    format: Literal["svg"]


SidecarOutput = RasterSidecarOutput | SVGSidecarOutput


class RawDevelopment(BaseModel):
    model_config = ConfigDict(extra="allow")

    decoder: str
    white_balance: str
    output_color: str
    auto_brightness: bool


class Sidecar(BaseModel):
    """JSON sidecar written next to prepared images. Outputs are referenced by filename only."""

    model_config = ConfigDict(extra="allow", populate_by_name=True, title="Image preparation sidecar")

    schema_uri: str | None = Field(default=SCHEMA_URL, alias="$schema")
    schema_version: Literal[1]
    source: SidecarSource
    metadata: StoredMetadata
    processing: SidecarProcessing
    outputs: list[SidecarOutput]
    original_copy: str | None = Field(default=None, description="Filename of the original copy next to the sidecar.")
    raw_development: RawDevelopment | None = Field(default=None, description="Present only for developed RAW sources.")

    @model_validator(mode="before")
    @classmethod
    def _upgrade_preview_format(cls, data: Any) -> Any:
        # Sidecars from unreleased versions stored a single variant's options directly in "processing".
        if isinstance(data, dict) and isinstance(data.get("processing"), dict):
            processing = data["processing"]
            if "variants" not in processing:
                options = dict(processing)
                copy_original = options.pop("copy_original", False)
                color_adjustment = options.pop("color_adjustment", None)
                upgraded_processing: dict[str, Any] = {
                    "copy_original": copy_original,
                    "variants": [{"options": options}],
                }
                if color_adjustment is not None:
                    upgraded_processing["color_adjustment"] = color_adjustment
                data = {**data, "processing": upgraded_processing}
        return data

    def to_json(self) -> bytes:
        data = self.model_dump(mode="json", by_alias=True)
        for variant, stored_variant in zip(self.processing.variants, data["processing"]["variants"], strict=True):
            overrides = variant.options.color_adjustment
            if overrides is None:
                stored_variant["options"].pop("color_adjustment", None)
            else:
                values = overrides.model_dump(exclude_none=True)
                if values:
                    stored_variant["options"]["color_adjustment"] = values
                else:
                    stored_variant["options"].pop("color_adjustment", None)
        if data.get("raw_development") is None:
            data.pop("raw_development", None)
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def sidecar_json_schema() -> dict[str, Any]:
    schema = Sidecar.model_json_schema(by_alias=True, mode="serialization")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_URL,
        **schema,
    }
