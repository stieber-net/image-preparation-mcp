import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import ExifTags, Image, ImageDraw

from image_preparation_mcp.access import AccessError, WriteAccess
from image_preparation_mcp.color import apply_color_adjustment
from image_preparation_mcp.models import (
    ColorAdjustment,
    ColorAdjustmentOverride,
    Crop,
    ImageJob,
    JobDefaults,
    Metadata,
    MetadataUpdate,
    ProcessingOptions,
    Variant,
    WorkflowError,
)
from image_preparation_mcp.processing import (
    _is_cr2,
    inspect_image,
    inventory_entry,
    process_batch,
    process_image,
    reprocess_image,
    update_metadata,
)


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source.png"
        Image.new("RGBA", (80, 40), (255, 0, 0, 128)).save(self.source)
        self.output = self.root / "output"

    @staticmethod
    def pixel(image: Image.Image, position: tuple[int, int] = (0, 0)) -> tuple[int, ...]:
        value = image.getpixel(position)
        if not isinstance(value, tuple):
            raise AssertionError(f"Expected a multi-channel pixel, got {value!r}.")
        return value

    def sidecar(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))


class PrepareImageTests(TempDirTestCase):
    def test_outputs_sidecar_copy_and_inventory(self):
        result = process_image(
            str(self.source),
            str(self.output),
            "photo",
            Metadata(title="A | B", creator="Author", license="CC BY 4.0", attribution="Author"),
            ProcessingOptions(max_width=20, max_height=20, aspect_width=1, aspect_height=1),
            copy_original=True,
        )
        self.assertEqual(len(result["outputs"]), 2)
        self.assertEqual((self.output / "photo.original.png").read_bytes(), self.source.read_bytes())
        with Image.open(self.output / "photo.jpg") as jpg, Image.open(self.output / "photo.webp") as webp:
            self.assertEqual((jpg.size, webp.size), ((20, 20), (20, 20)))
            self.assertEqual((jpg.mode, webp.mode), ("RGB", "RGBA"))
        sidecar = self.sidecar(self.output / "photo.json")
        self.assertEqual(sidecar["metadata"]["license"], "CC BY 4.0")
        self.assertEqual(sidecar["source"]["filename"], "source.png")
        self.assertTrue(sidecar["processing"]["copy_original"])
        self.assertNotIn(str(self.root), json.dumps(sidecar))
        entry = inventory_entry(str(self.output / "photo.json"))
        self.assertIn(r"A \| B", entry["markdown_row"])
        self.assertTrue(entry["markdown_header"].startswith("| Files |"))
        self.assertEqual(entry["entry"]["files"], ["photo.jpg", "photo.webp"])
        self.assertEqual(entry["entry"]["license"], "CC BY 4.0")
        self.assertTrue(any("transparency" in warning for warning in result["warnings"]))

    def test_dry_run_and_existing_file_protection(self):
        dry = process_image(str(self.source), str(self.output), "photo", dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(self.output.exists())
        self.output.mkdir()
        existing = self.output / "photo.webp"
        existing.write_bytes(b"keep")
        with self.assertRaisesRegex(WorkflowError, "photo.webp"):
            process_image(str(self.source), str(self.output), "photo")
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertFalse((self.output / "photo.jpg").exists())

    def test_exif_orientation_and_no_license_inference(self):
        source = self.root / "oriented.jpg"
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = "Artist"
        exif[33432] = "Copyright information"
        Image.new("RGB", (40, 20), "blue").save(source, exif=exif)
        details = inspect_image(str(source))
        self.assertEqual((details["width"], details["height"]), (20, 40))
        self.assertEqual(details["exif_suggestions"]["creator"], "Artist")
        process_image(str(source), str(self.output), "photo")
        self.assertEqual(self.sidecar(self.output / "photo.json")["metadata"]["license"], "")
        with Image.open(self.output / "photo.jpg") as result:
            self.assertEqual(result.size, (20, 40))
            self.assertFalse(result.getexif())

    def test_invalid_inputs_and_size_warning(self):
        with self.assertRaises(WorkflowError):
            process_image(str(self.source), str(self.output), "..")
        with self.assertRaises(ValueError):
            ProcessingOptions(aspect_width=16)
        with self.assertRaises(ValueError):
            ProcessingOptions(formats=["jpg", "jpg"])
        result = process_image(str(self.source), str(self.output), "x", options=ProcessingOptions(max_bytes=1))
        self.assertTrue(any("size limit" in warning for warning in result["warnings"]))

    def test_quality_floor_and_independent_byte_limit_downscaling(self):
        calls = []

        def fake_encode(image, fmt, options, embedded=None):
            calls.append((fmt, image.size))
            threshold = 50 if fmt == "jpg" else 80
            fits = image.width <= threshold
            size = 10 if fits else options.max_bytes + 1
            quality = options.quality if fits else options.min_quality
            return b"x" * size, quality

        options = ProcessingOptions(
            max_width=80,
            max_height=80,
            quality=80,
            min_quality=70,
            max_bytes=20,
            downscale_to_max_bytes=True,
            min_scale=0.5,
        )
        with patch("image_preparation_mcp.processing._encode", side_effect=fake_encode):
            result = process_image(str(self.source), str(self.output), "photo", options=options)

        outputs = result["outputs"]
        self.assertEqual([output["format"] for output in outputs], ["jpg", "webp"])
        self.assertLess(outputs[0]["width"], outputs[1]["width"])
        self.assertEqual((outputs[0]["quality"], outputs[1]["quality"]), (80, 80))
        self.assertEqual(outputs[1]["width"], 80)
        self.assertIn(("jpg", (80, 40)), calls)
        self.assertIn(("webp", (80, 40)), calls)

    def test_quality_reaches_configured_floor_before_warning(self):
        options = ProcessingOptions(formats=["jpg"], quality=75, min_quality=70, max_bytes=1)
        result = process_image(str(self.source), str(self.output), "floor", options=options)
        self.assertEqual(result["outputs"][0]["quality"], 70)
        self.assertTrue(any("minimum quality" in warning for warning in result["warnings"]))

    def test_downscaling_stops_at_min_scale_and_warns(self):
        options = ProcessingOptions(formats=["webp"], max_bytes=1, downscale_to_max_bytes=True, min_scale=0.5)
        with patch(
            "image_preparation_mcp.processing._encode",
            side_effect=lambda image, fmt, opts, embedded=None: (b"xx", opts.min_quality),
        ):
            result = process_image(str(self.source), str(self.output), "bounded", options=options)
        output = result["outputs"][0]
        self.assertEqual((output["width"], output["height"]), (40, 20))
        self.assertTrue(any("minimum scale" in warning for warning in result["warnings"]))

    def test_crop_is_normalized_and_uses_selected_region(self):
        source = self.root / "halves.png"
        image = Image.new("RGB", (100, 50), "red")
        ImageDraw.Draw(image).rectangle((50, 0, 99, 49), fill="blue")
        image.save(source)

        options = ProcessingOptions(
            formats=["webp"],
            max_width=100,
            max_height=100,
            crop=Crop(left=0.5, top=0, width=0.5, height=1),
        )
        result = process_image(str(source), str(self.output), "crop", options=options)
        self.assertEqual((result["outputs"][0]["width"], result["outputs"][0]["height"]), (50, 50))
        with Image.open(self.output / "crop.webp") as output:
            self.assertEqual(output.getpixel((25, 25)), (0, 0, 255))

    def test_crop_coordinates_follow_exif_oriented_source(self):
        source = self.root / "oriented.png"
        image = Image.new("RGB", (4, 2), "blue")
        ImageDraw.Draw(image).rectangle((0, 0, 1, 1), fill="red")
        exif = Image.Exif()
        exif[274] = 6
        image.save(source, exif=exif)

        result = process_image(
            str(source),
            str(self.output),
            "oriented",
            options=ProcessingOptions(
                formats=["webp"],
                max_width=100,
                max_height=100,
                crop=Crop(left=0, top=0, width=1, height=0.5),
            ),
        )
        self.assertEqual((result["outputs"][0]["width"], result["outputs"][0]["height"]), (2, 2))
        with Image.open(self.output / "oriented.webp") as output:
            pixel = output.getpixel((0, 0))
            if not isinstance(pixel, tuple):
                self.fail(f"Expected an RGB pixel, got {pixel!r}.")
            red, green, blue = pixel
            self.assertGreater(red, blue)
            self.assertLess(green, 10)

    def test_crop_bounds_and_aspect_ratio_are_validated(self):
        with self.assertRaisesRegex(ValueError, "fit within"):
            Crop(left=0.8, top=0, width=0.3, height=1)
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            ProcessingOptions(crop=Crop(left=0, top=0, width=1, height=1), aspect_width=1, aspect_height=1)
        with self.assertRaisesRegex(ValueError, "min_quality"):
            ProcessingOptions(quality=70, min_quality=75)

    def test_svg_is_copied_unchanged_with_sidecar_warning(self):
        source = self.root / "logo.svg"
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script><image href="https://example.test/a.png"/></svg>'
        source.write_bytes(svg)
        options = ProcessingOptions(formats=["svg"])

        inspected = inspect_image(str(source))
        self.assertEqual(inspected["format"], "SVG")
        self.assertIsNone(inspected["width"])
        self.assertIn("not parsed or sanitized", inspected["note"])

        result = process_image(
            str(source),
            str(self.output),
            "logo",
            Metadata(title="Logo", creator="Author"),
            options=options,
            copy_original=True,
            embed_credits=True,
        )
        self.assertEqual((self.output / "logo.svg").read_bytes(), svg)
        self.assertEqual((self.output / "logo.original.svg").read_bytes(), svg)
        self.assertTrue(any("not sanitized" in warning for warning in result["warnings"]))
        self.assertTrue(any("not added to SVG" in warning for warning in result["warnings"]))
        sidecar = self.sidecar(self.output / "logo.json")
        self.assertFalse(sidecar["processing"]["embed_credits"])
        output = sidecar["outputs"][0]
        self.assertEqual(output, {"filename": "logo.svg", "variant": None, "format": "svg", "bytes": len(svg)})
        import jsonschema

        from image_preparation_mcp.models import sidecar_json_schema

        jsonschema.validate(self.sidecar(self.output / "logo.json"), sidecar_json_schema())
        metadata_update = update_metadata(str(self.output / "logo.json"), MetadataUpdate(title="Updated"))
        self.assertFalse(any("reprocess_image" in warning for warning in metadata_update["warnings"]))

        reprocessed = reprocess_image(str(self.output / "logo.json"))
        self.assertEqual((self.output / "logo.svg").read_bytes(), svg)
        self.assertTrue(any("not sanitized" in warning for warning in reprocessed["warnings"]))

        batch_output = self.root / "batch-output"
        batch = process_batch(
            [
                ImageJob(
                    source_path=str(source),
                    basename="batch-logo",
                    output_dir=str(batch_output),
                    options=options,
                )
            ]
        )
        self.assertEqual(batch["status"], "completed")
        self.assertEqual((batch_output / "batch-logo.svg").read_bytes(), svg)

    def test_svg_requires_explicit_format_and_cannot_be_created_from_raster(self):
        source = self.root / "logo.svg"
        source.write_text("<svg/>", encoding="utf-8")
        empty = self.root / "empty.svg"
        empty.write_bytes(b"")
        with self.assertRaisesRegex(WorkflowError, "empty"):
            inspect_image(str(empty))
        with self.assertRaisesRegex(WorkflowError, r"formats=\['svg'\]"):
            process_image(str(source), str(self.output), "logo")
        with self.assertRaisesRegex(WorkflowError, "only when the source"):
            process_image(str(self.source), str(self.output), "logo", options=ProcessingOptions(formats=["svg"]))
        with self.assertRaisesRegex(WorkflowError, "not supported for SVG"):
            process_image(
                str(source),
                str(self.output),
                "adjusted-logo",
                options=ProcessingOptions(formats=["svg"]),
                color_adjustment=ColorAdjustment(temperature=20),
            )
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            ProcessingOptions(formats=["svg", "webp"])
        self.assertFalse(self.output.exists())

    def test_inventory_entry_aggregates_immediate_sidecars_in_directory(self):
        process_image(str(self.source), str(self.output), "a", Metadata(title="A"))
        process_image(str(self.source), str(self.output), "b", Metadata(title="B"))

        result = inventory_entry(str(self.output))
        self.assertEqual(result["count"], 2)
        self.assertEqual([entry["entry"]["title"] for entry in result["entries"]], ["A", "B"])
        self.assertEqual(len(result["markdown_rows"]), 2)
        self.assertEqual(result["markdown_table"].count("| Files |"), 1)

    def test_inventory_entry_rejects_invalid_json_in_directory(self):
        self.output.mkdir()
        (self.output / "not-a-sidecar.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(WorkflowError):
            inventory_entry(str(self.output))

    def test_separate_sidecar_dir_holds_sidecar_and_original(self):
        private = self.root / "private"
        private.mkdir()
        (private / "photo.json").write_text("keep", encoding="utf-8")
        with self.assertRaises(WorkflowError):
            process_image(str(self.source), str(self.output), "photo", sidecar_dir=str(private))
        self.assertFalse(self.output.exists())
        (private / "photo.json").unlink()
        result = process_image(
            str(self.source),
            str(self.output),
            "photo",
            Metadata(caption="Caption"),
            ProcessingOptions(formats=["webp"]),
            copy_original=True,
            sidecar_dir=str(private),
        )
        self.assertEqual(sorted(p.name for p in self.output.iterdir()), ["photo.webp"])
        self.assertEqual(sorted(p.name for p in private.iterdir()), ["photo.json", "photo.original.png"])
        self.assertEqual(result["sidecar"], str(private / "photo.json"))
        self.assertEqual(self.sidecar(private / "photo.json")["metadata"]["caption"], "Caption")

    def test_variants_share_one_sidecar(self):
        variants = [
            Variant(options=ProcessingOptions(formats=["webp"], max_width=40, aspect_width=2, aspect_height=1)),
            Variant(name="og", options=ProcessingOptions(formats=["webp", "jpg"], max_width=30, max_height=30)),
        ]
        result = process_image(str(self.source), str(self.output), "hero", variants=variants)
        self.assertEqual(
            [(o["filename"], o["variant"]) for o in result["outputs"]],
            [("hero.webp", None), ("hero-og.webp", "og"), ("hero-og.jpg", "og")],
        )
        self.assertEqual(
            sorted(p.name for p in self.output.iterdir()), ["hero-og.jpg", "hero-og.webp", "hero.json", "hero.webp"]
        )
        with Image.open(self.output / "hero.webp") as hero, Image.open(self.output / "hero-og.webp") as og:
            self.assertEqual((hero.size, og.size), ((40, 20), (30, 15)))
        sidecar = self.sidecar(self.output / "hero.json")
        self.assertEqual([v["name"] for v in sidecar["processing"]["variants"]], [None, "og"])

    def test_invalid_variant_combinations(self):
        with self.assertRaisesRegex(WorkflowError, "either options or variants"):
            process_image(str(self.source), str(self.output), "x", options=ProcessingOptions(), variants=[Variant()])
        with self.assertRaisesRegex(WorkflowError, "unique"):
            process_image(str(self.source), str(self.output), "x", variants=[Variant(), Variant()])
        with self.assertRaises(ValueError):
            Variant(name="Bad Name")
        self.assertFalse(self.output.exists())

    def test_invalid_sidecar_is_reported(self):
        sidecar = self.root / "invalid.json"
        sidecar.write_text("[]", encoding="utf-8")
        with self.assertRaises(WorkflowError):
            inventory_entry(str(sidecar))
        with self.assertRaises(WorkflowError):
            update_metadata(str(sidecar), MetadataUpdate(license="CC0"))
        self.assertEqual(sidecar.read_text(encoding="utf-8"), "[]")

    def test_sidecar_with_path_in_output_filename_is_rejected(self):
        process_image(str(self.source), str(self.output), "photo")
        path = self.output / "photo.json"
        data = self.sidecar(path)
        data["outputs"][0]["filename"] = "../escape.jpg"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(WorkflowError, "invalid filename"):
            reprocess_image(str(path))

    def test_update_metadata_changes_only_given_fields(self):
        process_image(str(self.source), str(self.output), "photo", Metadata(title="T", creator="Old", notes="n"))
        path = self.output / "photo.json"
        before = self.sidecar(path)
        dry = update_metadata(str(path), MetadataUpdate(creator="New"), dry_run=True)
        self.assertEqual(dry["changed_fields"], ["creator"])
        self.assertEqual(self.sidecar(path), before)
        result = update_metadata(str(path), MetadataUpdate(creator="New", notes="", caption="C", title="T"))
        self.assertEqual(result["changed_fields"], ["caption", "creator", "notes"])
        after = self.sidecar(path)
        self.assertEqual(
            [after["metadata"][key] for key in ("title", "creator", "notes", "caption")], ["T", "New", "", "C"]
        )
        self.assertEqual(
            {k: v for k, v in after.items() if k != "metadata"}, {k: v for k, v in before.items() if k != "metadata"}
        )
        self.assertEqual([p.name for p in self.output.iterdir() if p.name.startswith(".")], [])


class WriteAccessTests(TempDirTestCase):
    def test_writes_outside_allowed_directories_are_rejected(self):
        access = WriteAccess([self.root / "allowed"])
        with self.assertRaisesRegex(AccessError, "not allowed"):
            process_image(str(self.source), str(self.output), "photo", access=access)
        with self.assertRaisesRegex(AccessError, "not allowed"):
            process_image(str(self.source), str(self.root / "allowed" / ".." / "output"), "photo", access=access)
        process_image(str(self.source), str(self.root / "allowed" / "sub"), "photo", access=access)
        self.assertFalse(self.output.exists())

    def test_default_is_working_directory_except_home_and_root(self):
        self.assertEqual(WriteAccess.from_config([], self.root).roots, (self.root,))
        self.assertEqual(
            WriteAccess.from_config(["a", str(self.output)], self.root).roots, (self.root / "a", self.output)
        )
        for denied in (Path.home(), Path(self.root.anchor)):
            access = WriteAccess.from_config([], denied)
            self.assertEqual(access.roots, ())
            with self.assertRaisesRegex(AccessError, "--allow"):
                access.check(self.output)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks unavailable")
    def test_symlink_out_of_allowed_directory_is_rejected(self):
        allowed = self.root / "allowed"
        allowed.mkdir()
        try:
            (allowed / "link").symlink_to(self.output, target_is_directory=True)
        except OSError:
            self.skipTest("creating symlinks is not permitted")
        with self.assertRaises(AccessError):
            WriteAccess([allowed]).check(allowed / "link" / "photo.jpg")


class BatchTests(TempDirTestCase):
    def test_defaults_are_merged_and_each_job_reports_status(self):
        other = self.root / "other.png"
        Image.new("RGB", (30, 30), "green").save(other)
        result = process_batch(
            [
                ImageJob(source_path=str(self.source), basename="a", metadata=MetadataUpdate(title="A")),
                ImageJob(
                    source_path=str(other),
                    basename="b",
                    metadata=MetadataUpdate(creator="Other"),
                    options=ProcessingOptions(formats=["jpg"]),
                ),
            ],
            JobDefaults(
                output_dir=str(self.output),
                metadata=MetadataUpdate(creator="Shared", license="CC0"),
                options=ProcessingOptions(formats=["webp"]),
            ),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual([job["status"] for job in result["jobs"]], ["ok", "ok"])
        self.assertEqual(sorted(p.name for p in self.output.iterdir()), ["a.json", "a.webp", "b.jpg", "b.json"])
        a, b = self.sidecar(self.output / "a.json"), self.sidecar(self.output / "b.json")
        self.assertEqual(
            (a["metadata"]["title"], a["metadata"]["creator"], a["metadata"]["license"]), ("A", "Shared", "CC0")
        )
        self.assertEqual((b["metadata"]["creator"], b["metadata"]["license"]), ("Other", "CC0"))

    def test_color_adjustments_use_job_defaults_and_job_overrides(self):
        result = process_batch(
            [
                ImageJob(source_path=str(self.source), basename="default"),
                ImageJob(
                    source_path=str(self.source),
                    basename="override",
                    color_adjustment=ColorAdjustment(temperature=-80),
                ),
            ],
            JobDefaults(
                output_dir=str(self.output),
                color_adjustment=ColorAdjustment(temperature=80),
            ),
        )
        self.assertEqual(result["status"], "completed")
        default = self.sidecar(self.output / "default.json")["processing"]["color_adjustment"]
        override = self.sidecar(self.output / "override.json")["processing"]["color_adjustment"]
        self.assertEqual(default["temperature"], 80)
        self.assertEqual(override["temperature"], -80)


class ColorAdjustmentTests(TempDirTestCase):
    def test_temperature_and_tint_shift_color_and_preserve_alpha(self):
        source = Image.new("RGBA", (1, 1), (128, 128, 128, 73))
        warm = apply_color_adjustment(source, ColorAdjustment(temperature=100))
        cool = apply_color_adjustment(source, ColorAdjustment(temperature=-100))
        magenta = apply_color_adjustment(source, ColorAdjustment(tint=100))
        green = apply_color_adjustment(source, ColorAdjustment(tint=-100))
        try:
            warm_pixel = self.pixel(warm)
            cool_pixel = self.pixel(cool)
            magenta_pixel = self.pixel(magenta)
            green_pixel = self.pixel(green)
            self.assertGreater(warm_pixel[0], warm_pixel[2])
            self.assertGreater(cool_pixel[2], cool_pixel[0])
            self.assertGreater(magenta_pixel[0], magenta_pixel[1])
            self.assertGreater(magenta_pixel[2], magenta_pixel[1])
            self.assertGreater(green_pixel[1], green_pixel[0])
            self.assertGreater(green_pixel[1], green_pixel[2])
            self.assertEqual([pixel[3] for pixel in (warm_pixel, cool_pixel, magenta_pixel, green_pixel)], [73] * 4)
        finally:
            source.close()
            warm.close()
            cool.close()
            magenta.close()
            green.close()

    def test_enhancement_neutral_values_and_bounds(self):
        source = Image.new("RGB", (2, 1))
        source.putpixel((0, 0), (200, 30, 30))
        source.putpixel((1, 0), (30, 200, 30))
        neutral = apply_color_adjustment(source, ColorAdjustment())
        grayscale = apply_color_adjustment(source, ColorAdjustment(saturation=0))
        dark = apply_color_adjustment(source, ColorAdjustment(brightness=0))
        try:
            self.assertEqual(neutral.tobytes(), source.tobytes())
            grayscale_pixel = self.pixel(grayscale)
            self.assertEqual(grayscale_pixel[0], grayscale_pixel[1])
            self.assertEqual(self.pixel(dark), (0, 0, 0))
        finally:
            source.close()
            neutral.close()
            grayscale.close()
            dark.close()
        with self.assertRaises(ValueError):
            ColorAdjustment(temperature=101)
        with self.assertRaises(ValueError):
            ColorAdjustmentOverride(contrast=201)

    def test_global_color_settings_and_partial_variant_overrides_reprocess(self):
        source = self.root / "gray.png"
        Image.new("RGB", (8, 8), (128, 128, 128)).save(source)
        result = process_image(
            str(source),
            str(self.output),
            "gray",
            color_adjustment=ColorAdjustment(temperature=80, saturation=140),
            variants=[
                Variant(options=ProcessingOptions(formats=["webp"])),
                Variant(
                    name="cool",
                    options=ProcessingOptions(
                        formats=["webp"], color_adjustment=ColorAdjustmentOverride(temperature=-80)
                    ),
                ),
                Variant(
                    name="reset",
                    options=ProcessingOptions(
                        formats=["webp"],
                        color_adjustment=ColorAdjustmentOverride(temperature=0, saturation=100),
                    ),
                ),
            ],
            copy_original=True,
        )
        sidecar_path = Path(result["sidecar"])
        sidecar = self.sidecar(sidecar_path)
        self.assertEqual(sidecar["processing"]["color_adjustment"]["temperature"], 80)
        self.assertIsNone(sidecar["processing"]["variants"][0]["options"].get("color_adjustment"))
        self.assertEqual(sidecar["processing"]["variants"][1]["options"]["color_adjustment"], {"temperature": -80})
        self.assertEqual(
            sidecar["processing"]["variants"][2]["options"]["color_adjustment"],
            {"temperature": 0, "saturation": 100},
        )

        with Image.open(self.output / "gray.webp") as warm, Image.open(self.output / "gray-cool.webp") as cool:
            warm_pixel = self.pixel(warm)
            cool_pixel = self.pixel(cool)
            self.assertGreater(warm_pixel[0], warm_pixel[2])
            self.assertGreater(cool_pixel[2], cool_pixel[0])

        reprocessed = reprocess_image(str(sidecar_path), source_path=str(source), dry_run=True)
        self.assertTrue(reprocessed["dry_run"])
        reprocess_image(str(sidecar_path), source_path=str(source))
        stored = self.sidecar(sidecar_path)
        self.assertEqual(stored["processing"]["color_adjustment"]["temperature"], 80)
        self.assertEqual(stored["processing"]["variants"][1]["options"]["color_adjustment"], {"temperature": -80})
        reprocess_image(
            str(sidecar_path),
            source_path=str(source),
            color_adjustment=ColorAdjustment(temperature=-60),
        )
        updated = self.sidecar(sidecar_path)
        self.assertEqual(updated["processing"]["color_adjustment"]["temperature"], -60)
        self.assertEqual(updated["processing"]["variants"][1]["options"]["color_adjustment"], {"temperature": -80})

    def test_precheck_failure_writes_nothing(self):
        broken = self.root / "broken.png"
        broken.write_bytes(b"no image")
        jobs = [
            ImageJob(source_path=str(self.source), basename="a"),
            ImageJob(source_path=str(broken), basename="b"),
            ImageJob(source_path=str(self.source), basename="a"),
        ]
        result = process_batch(jobs, JobDefaults(output_dir=str(self.output)))
        self.assertEqual(result["status"], "precheck_failed")
        self.assertEqual([job["status"] for job in result["jobs"]], ["ok", "error", "error"])
        self.assertIn("Unable to read", result["jobs"][1]["error"])
        self.assertIn("job 0", result["jobs"][2]["error"])
        self.assertFalse(self.output.exists())
        missing = process_batch([ImageJob(source_path=str(self.source), basename="a")])
        self.assertIn("output_dir", missing["jobs"][0]["error"])


class ReprocessTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        process_image(
            str(self.source),
            str(self.output),
            "photo",
            Metadata(creator="Author"),
            ProcessingOptions(max_width=40),
            copy_original=True,
        )
        self.path = self.output / "photo.json"

    def test_new_variants_replace_own_outputs_and_delete_obsolete_ones(self):
        variants = [
            Variant(options=ProcessingOptions(formats=["webp"], max_width=20)),
            Variant(name="small", options=ProcessingOptions(formats=["webp"], max_width=10)),
        ]
        dry = reprocess_image(str(self.path), variants=variants, dry_run=True)
        self.assertEqual(
            (dry["replaced"], dry["created"], dry["deleted"]), (["photo.webp"], ["photo-small.webp"], ["photo.jpg"])
        )
        self.assertTrue((self.output / "photo.jpg").exists())
        reprocess_image(str(self.path), variants=variants)
        self.assertEqual(
            sorted(p.name for p in self.output.iterdir()),
            ["photo-small.webp", "photo.json", "photo.original.png", "photo.webp"],
        )
        with Image.open(self.output / "photo.webp") as image:
            self.assertEqual(image.width, 20)
        sidecar = self.sidecar(self.path)
        self.assertEqual(sidecar["metadata"]["creator"], "Author")
        self.assertEqual([o["filename"] for o in sidecar["outputs"]], ["photo.webp", "photo-small.webp"])
        again = reprocess_image(str(self.path))
        self.assertEqual((again["replaced"], again["deleted"]), (["photo.webp", "photo-small.webp"], []))

    def test_source_hash_and_foreign_files_are_checked(self):
        other = self.root / "other.png"
        Image.new("RGB", (5, 5)).save(other)
        with self.assertRaisesRegex(WorkflowError, "SHA-256"):
            reprocess_image(str(self.path), source_path=str(other))
        (self.output / "photo-og.webp").write_bytes(b"foreign")
        with self.assertRaisesRegex(WorkflowError, "photo-og.webp"):
            reprocess_image(str(self.path), variants=[Variant(name="og")])
        (self.output / "photo.original.png").unlink()
        with self.assertRaisesRegex(WorkflowError, "source_path"):
            reprocess_image(str(self.path))
        result = reprocess_image(str(self.path), source_path=str(self.source))
        self.assertTrue(any("original copy" in warning for warning in result["warnings"]))
        with self.assertRaisesRegex(WorkflowError, "output_dir"):
            reprocess_image(str(self.path), output_dir=str(self.root), source_path=str(self.source))

    def test_failure_restores_previous_files(self):
        before = {p.name: p.read_bytes() for p in self.output.iterdir()}
        real_replace = os.replace
        calls = 0

        def failing_replace(src, dst):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("disk full")
            real_replace(src, dst)

        with patch("image_preparation_mcp.processing.os.replace", failing_replace), self.assertRaises(OSError):
            reprocess_image(str(self.path), options=ProcessingOptions(formats=["webp"], max_width=10))
        self.assertEqual({p.name: p.read_bytes() for p in self.output.iterdir()}, before)

    def test_preview_sidecar_format_is_read(self):
        data = self.sidecar(self.path)
        variant = data["processing"]["variants"][0]["options"]
        data["processing"] = {**variant, "copy_original": True}
        for output in data["outputs"]:
            del output["variant"]
        del data["$schema"]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        update_metadata(str(self.path), MetadataUpdate(license="CC0"))
        upgraded = self.sidecar(self.path)
        self.assertEqual(upgraded["processing"]["variants"][0]["options"]["max_width"], 40)
        self.assertTrue(upgraded["processing"]["copy_original"])
        self.assertIn("$schema", upgraded)


class PreviewTests(TempDirTestCase):
    def _track_preview(self, result: dict) -> Path:
        page = Path(result["preview_page"])
        self.addCleanup(shutil.rmtree, page.parent, ignore_errors=True)
        return page

    def test_preview_page_and_contact_sheet_do_not_write_project_outputs(self):
        result = process_image(str(self.source), str(self.output), "preview&photo", preview=True)
        page = self._track_preview(result)

        self.assertTrue(result["dry_run"])
        self.assertFalse(self.output.exists())
        self.assertFalse(result["preview_opened"])
        self.assertTrue(page.is_file())
        document = page.read_text(encoding="utf-8")
        self.assertIn("image-0000.jpg", document)
        self.assertIn("image-0001.webp", document)
        self.assertIn("preview&amp;photo.jpg", document)
        self.assertNotIn("preview&photo.jpg", document)
        self.assertIn("Dimensions", document)
        self.assertIn("Quality", document)

        with Image.open(io.BytesIO(result["_preview_image"])) as contact_sheet:
            self.assertEqual(contact_sheet.format, "JPEG")
            self.assertLessEqual(max(contact_sheet.size), 1024)
        with Image.open(page.parent / "image-0000.jpg") as output:
            self.assertEqual((output.width, output.height), (80, 40))

    def test_preview_opens_only_on_request_and_open_requires_preview(self):
        with patch("image_preparation_mcp.preview.webbrowser.open", return_value=True) as open_browser:
            result = process_image(str(self.source), str(self.output), "open", preview=True, open_preview=True)
        self._track_preview(result)
        self.assertTrue(result["preview_opened"])
        open_browser.assert_called_once_with(Path(result["preview_page"]).as_uri())

        with self.assertRaisesRegex(WorkflowError, "open requires preview=true"):
            process_image(str(self.source), str(self.output), "invalid", open_preview=True)
        self.assertFalse(self.output.exists())

    def test_svg_preview_is_html_only_and_keeps_source_bytes(self):
        source = self.root / "source.svg"
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        source.write_bytes(svg)

        result = process_image(
            str(source), str(self.output), "vector", options=ProcessingOptions(formats=["svg"]), preview=True
        )
        page = self._track_preview(result)

        self.assertNotIn("_preview_image", result)
        document = page.read_text(encoding="utf-8")
        self.assertIn('<img src="image-0000.svg"', document)
        self.assertNotIn('<a href="image-0000.svg"', document)
        self.assertNotIn("<script>", document)
        self.assertEqual((page.parent / "image-0000.svg").read_bytes(), svg)
        self.assertFalse(self.output.exists())

    def test_batch_preview_creates_one_page_and_one_thumbnail_per_raster_job(self):
        second = self.root / "second.png"
        Image.new("RGB", (20, 40), "blue").save(second)
        output = self.root / "batch"
        jobs = [
            ImageJob(source_path=str(self.source), basename="first", output_dir=str(output)),
            ImageJob(source_path=str(second), basename="second", output_dir=str(output)),
        ]

        result = process_batch(jobs, preview=True)
        page = self._track_preview(result)

        self.assertTrue(result["dry_run"])
        self.assertEqual(result["status"], "completed")
        self.assertFalse(output.exists())
        document = page.read_text(encoding="utf-8")
        self.assertIn("Job 1: first", document)
        self.assertIn("Job 2: second", document)
        self.assertEqual(document.count("<figure>"), 4)
        with Image.open(io.BytesIO(result["_preview_image"])) as overview:
            self.assertLessEqual(max(overview.size), 1024)

    def test_reprocess_preview_leaves_sidecar_and_existing_outputs_unchanged(self):
        prepared = process_image(str(self.source), str(self.output), "existing", copy_original=True)
        sidecar = Path(prepared["sidecar"])
        sidecar_before = sidecar.read_bytes()
        jpg_before = (self.output / "existing.jpg").read_bytes()
        webp_before = (self.output / "existing.webp").read_bytes()

        result = reprocess_image(
            str(sidecar),
            options=ProcessingOptions(formats=["jpg"], max_width=20),
            preview=True,
        )
        page = self._track_preview(result)

        self.assertTrue(result["dry_run"])
        self.assertEqual(result["replaced"], ["existing.jpg"])
        self.assertEqual(result["deleted"], ["existing.webp"])
        self.assertEqual(sidecar.read_bytes(), sidecar_before)
        self.assertEqual((self.output / "existing.jpg").read_bytes(), jpg_before)
        self.assertEqual((self.output / "existing.webp").read_bytes(), webp_before)
        self.assertIn("existing.jpg", page.read_text(encoding="utf-8"))

    def test_each_preview_call_cleans_owned_directories_older_than_24_hours(self):
        preview_root = Path(tempfile.gettempdir()) / "image-preparation-mcp" / "previews"
        preview_root.mkdir(parents=True, exist_ok=True)
        expired = preview_root / f"preview-{'a' * 32}"
        expired.mkdir()
        self.addCleanup(shutil.rmtree, expired, ignore_errors=True)
        old_time = time.time() - 24 * 60 * 60 - 1
        os.utime(expired, (old_time, old_time))

        result = process_image(str(self.source), str(self.output), "cleanup", preview=True)
        self._track_preview(result)

        self.assertFalse(expired.exists())

    def test_preview_page_enforces_temporary_size_limit(self):
        preview_root = Path(tempfile.gettempdir()) / "image-preparation-mcp" / "previews"
        preview_root.mkdir(parents=True, exist_ok=True)
        before = {path.name for path in preview_root.iterdir()}
        with (
            patch("image_preparation_mcp.preview.MAX_PREVIEW_BYTES", 1),
            self.assertRaisesRegex(WorkflowError, "temporary preview limit"),
        ):
            process_image(str(self.source), str(self.output), "too-large", preview=True)
        self.assertFalse(self.output.exists())
        self.assertEqual({path.name for path in preview_root.iterdir()}, before)


class EmbeddedMetadataTests(TempDirTestCase):
    def test_color_profile_is_converted_to_srgb_or_ignored_with_warning(self):
        from PIL import ImageCms

        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        tagged = self.root / "tagged.jpg"
        Image.new("RGB", (20, 20), "green").save(tagged, icc_profile=srgb)
        result = process_image(str(tagged), str(self.output), "tagged")
        self.assertEqual(result["warnings"], [])
        for name in ("tagged.jpg", "tagged.webp"):
            with Image.open(self.output / name) as image:
                icc = image.info.get("icc_profile")
                self.assertIsInstance(icc, bytes)
                assert isinstance(icc, bytes)
                description = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(icc)))
                self.assertIn("sRGB", description)
                self.assertNotIn("xmp", image.info)
        broken = self.root / "broken.jpg"
        Image.new("RGB", (20, 20), "green").save(broken, icc_profile=b"not a profile")
        result = process_image(str(broken), str(self.output), "broken")
        self.assertTrue(any("color profile" in warning for warning in result["warnings"]))
        with Image.open(self.output / "broken.jpg") as image:
            self.assertIsNone(image.info.get("icc_profile"))

    def test_embedded_credits_follow_the_sidecar(self):
        metadata = Metadata(creator="Jörg Müller", license="CC BY 4.0", attribution="Photo: J. Mueller")
        process_image(str(self.source), str(self.output), "photo", metadata, copy_original=True, embed_credits=True)
        with Image.open(self.output / "photo.jpg") as image:
            xmp = image.info["xmp"].decode("utf-8")
            exif = image.getexif()
        self.assertIn("Jörg Müller", xmp)
        self.assertIn("CC BY 4.0", xmp)
        self.assertNotIn(ExifTags.Base.Artist, exif)
        self.assertEqual(exif[ExifTags.Base.Copyright], "Photo: J. Mueller")
        path = self.output / "photo.json"
        self.assertTrue(self.sidecar(path)["processing"]["embed_credits"])
        result = update_metadata(str(path), MetadataUpdate(creator="Jane Doe"))
        self.assertTrue(any("reprocess_image" in warning for warning in result["warnings"]))
        self.assertEqual(update_metadata(str(path), MetadataUpdate(title="T"))["warnings"], [])
        reprocess_image(str(path))
        with Image.open(self.output / "photo.webp") as image:
            self.assertIn(b"Jane Doe", image.info["xmp"])
        self.assertTrue(self.sidecar(path)["processing"]["embed_credits"])
        reprocess_image(str(path), embed_credits=False)
        with Image.open(self.output / "photo.webp") as image:
            self.assertNotIn("xmp", image.info)

    def test_embedding_without_credit_fields_warns(self):
        result = process_image(str(self.source), str(self.output), "photo", Metadata(title="T"), embed_credits=True)
        self.assertTrue(any("nothing was embedded" in warning for warning in result["warnings"]))


class SchemaTests(TempDirTestCase):
    def test_schema_file_is_current_and_validates_sidecars(self):
        import jsonschema

        from image_preparation_mcp.models import sidecar_json_schema

        schema_file = Path(__file__).parents[1] / "schema" / "sidecar-v1.json"
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        self.assertEqual(schema, sidecar_json_schema(), "Regenerate with: image-preparation-mcp schema")
        process_image(
            str(self.source),
            str(self.output),
            "photo",
            variants=[Variant(), Variant(name="og", options=ProcessingOptions(formats=["webp"]))],
        )
        jsonschema.validate(self.sidecar(self.output / "photo.json"), schema)


class CR2Tests(TempDirTestCase):
    def test_cr2_is_developed_and_metadata_is_read_separately(self):
        source = self.root / "source.CR2"
        exif = Image.Exif()
        exif[315] = "Artist"
        exif[274] = 6
        exif[ExifTags.IFD.Exif] = {36867: "2020:01:02 03:04:05"}
        Image.new("RGB", (4, 2), "red").save(source, format="PNG", exif=exif)
        raw = MagicMock()
        raw.sizes = SimpleNamespace(raw_width=20, raw_height=10)
        raw.postprocess.return_value = np.zeros((10, 20, 3), dtype=np.uint8)
        manager = MagicMock()
        manager.__enter__.return_value = raw
        with patch("image_preparation_mcp.processing.rawpy.imread", return_value=manager):
            details = inspect_image(str(source))
            self.assertEqual((details["format"], details["width"], details["height"]), ("CR2", 20, 10))
            self.assertEqual(details["exif_suggestions"]["creator"], "Artist")
            self.assertEqual(details["exif_suggestions"]["date_taken"], "2020:01:02 03:04:05")
            result = process_image(str(source), str(self.output), "photo")
        self.assertEqual(result["outputs"][0]["width"], 20)
        sidecar = self.sidecar(self.output / "photo.json")
        self.assertEqual(sidecar["raw_development"]["output_color"], "sRGB")
        self.assertEqual(sidecar["metadata"]["license"], "")

    def test_invalid_cr2_is_not_decoded_as_a_preview(self):
        source = self.root / "broken.CR2"
        source.write_bytes(b"not a RAW file")
        with self.assertRaisesRegex(WorkflowError, "Unable to develop CR2"):
            inspect_image(str(source))
        with self.assertRaisesRegex(WorkflowError, "Unable to develop CR2"):
            process_image(str(source), str(self.output), "photo")
        self.assertFalse(self.output.exists())

    def test_cr2_sensor_size_is_checked_before_developing(self):
        source = self.root / "large.CR2"
        source.write_bytes(b"RAW")
        raw = MagicMock()
        raw.sizes = SimpleNamespace(raw_width=60_000_001, raw_height=1)
        manager = MagicMock()
        manager.__enter__.return_value = raw
        with (
            patch("image_preparation_mcp.processing.rawpy.imread", return_value=manager),
            self.assertRaisesRegex(WorkflowError, "60 megapixel"),
        ):
            inspect_image(str(source))
        raw.postprocess.assert_not_called()

    def test_cr2_signature_is_recognized_without_extension(self):
        self.assertTrue(_is_cr2(b"II*\x00\x10\x00\x00\x00CR\x02\x00", Path("raw.dat")))


class CLITests(TempDirTestCase):
    def test_skill_install_does_not_replace_a_differing_copy(self):
        from image_preparation_mcp.cli import main, skill_text

        def run(*args: str) -> int:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return main(list(args))

        self.assertIn("name: image-preparation", skill_text())
        self.assertEqual(run("skill", "--install", str(self.root)), 0)
        installed = self.root / "image-preparation" / "SKILL.md"
        self.assertEqual(installed.read_text(encoding="utf-8"), skill_text())
        installed.write_text("changed", encoding="utf-8")
        self.assertEqual(run("skill", "--install", str(self.root)), 1)
        self.assertEqual(installed.read_text(encoding="utf-8"), "changed")
        self.assertEqual(run("skill", "--install", str(self.root), "--force"), 0)
        self.assertEqual(installed.read_text(encoding="utf-8"), skill_text())


class MCPIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_server(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source.png"
            Image.new("RGB", (32, 16), "blue").save(source)
            output = root / "output"
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "image_preparation_mcp", "--allow", str(output)]
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                init = await session.initialize()
                self.assertEqual(init.server_info.name, "image-preparation")
                self.assertIn(str(output), init.instructions or "")
                tools = await session.list_tools()
                self.assertEqual(
                    {tool.name for tool in tools.tools},
                    {
                        "inspect_source",
                        "prepare_image",
                        "prepare_images",
                        "reprocess_image",
                        "update_metadata",
                        "inventory_entry",
                    },
                )
                prepare_schema = next(tool.input_schema for tool in tools.tools if tool.name == "prepare_image")
                self.assertIn("preview", prepare_schema["properties"])
                self.assertIn("open", prepare_schema["properties"])
                self.assertIn("color_adjustment", prepare_schema["properties"])
                inspected = await session.call_tool("inspect_source", {"source_path": str(source)})
                self.assertFalse(inspected.is_error)
                self.assertEqual((inspected.structured_content or {})["width"], 32)
                outside = await session.call_tool(
                    "prepare_image", {"source_path": str(source), "output_dir": str(root / "x"), "basename": "t"}
                )
                self.assertTrue(outside.is_error)
                prepared = await session.call_tool(
                    "prepare_image",
                    {
                        "source_path": str(source),
                        "output_dir": str(output),
                        "basename": "test",
                        "metadata": {"creator": "Artist", "license": "CC BY 4.0"},
                        "color_adjustment": {"temperature": 50, "tint": 20},
                        "variants": [
                            {"options": {"max_width": 16}},
                            {
                                "name": "og",
                                "options": {"formats": ["jpg"], "color_adjustment": {"temperature": -30}},
                            },
                        ],
                    },
                )
                self.assertFalse(prepared.is_error)
                self.assertTrue((output / "test.webp").exists())
                self.assertTrue((output / "test-og.jpg").exists())
                sidecar = json.loads((output / "test.json").read_text(encoding="utf-8"))
                self.assertEqual(sidecar["processing"]["color_adjustment"]["temperature"], 50)
                self.assertEqual(
                    sidecar["processing"]["variants"][1]["options"]["color_adjustment"]["temperature"], -30
                )
                duplicate = await session.call_tool(
                    "prepare_image", {"source_path": str(source), "output_dir": str(output), "basename": "test"}
                )
                self.assertTrue(duplicate.is_error)
                batch = await session.call_tool(
                    "prepare_images",
                    {"jobs": [{"source_path": str(source), "basename": "b"}], "defaults": {"output_dir": str(output)}},
                )
                self.assertEqual((batch.structured_content or {})["status"], "completed")
                preview = await session.call_tool(
                    "prepare_image",
                    {
                        "source_path": str(source),
                        "output_dir": str(output),
                        "basename": "previewed",
                        "preview": True,
                    },
                )
                self.assertFalse(preview.is_error)
                preview_data = preview.structured_content or {}
                preview_page = Path(preview_data["preview_page"])
                self.addCleanup(shutil.rmtree, preview_page.parent, ignore_errors=True)
                self.assertTrue(preview_data["dry_run"])
                self.assertFalse((output / "previewed.jpg").exists())
                image_blocks = [block for block in preview.content if block.type == "image"]
                self.assertEqual(len(image_blocks), 1)
                self.assertEqual(image_blocks[0].mime_type, "image/jpeg")
                with Image.open(io.BytesIO(base64.b64decode(image_blocks[0].data))) as inline_image:
                    self.assertLessEqual(max(inline_image.size), 1024)
                sidecar = str(output / "test.json")
                inventory = await session.call_tool("inventory_entry", {"sidecar_path": sidecar})
                self.assertIn("Artist", (inventory.structured_content or {})["markdown_row"])
                updated = await session.call_tool(
                    "update_metadata", {"sidecar_path": sidecar, "metadata": {"caption": "Caption"}}
                )
                self.assertEqual((updated.structured_content or {})["changed_fields"], ["caption"])
                reprocessed = await session.call_tool(
                    "reprocess_image", {"sidecar_path": sidecar, "source_path": str(source), "dry_run": True}
                )
                self.assertFalse(reprocessed.is_error)
                self.assertEqual((reprocessed.structured_content or {})["deleted"], [])

    @unittest.skipUnless(os.environ.get("IMAGE_PREPARATION_TEST_CR2"), "No local CR2 fixture specified")
    async def test_real_cr2_over_stdio(self):
        source = Path(os.environ["IMAGE_PREPARATION_TEST_CR2"])
        original_hash = hashlib.sha256(source.read_bytes()).digest()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "image_preparation_mcp", "--allow", temp]
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                details = await session.call_tool("inspect_source", {"source_path": str(source)})
                self.assertFalse(details.is_error)
                inspected = details.structured_content or {}
                self.assertEqual(inspected["format"], "CR2")
                self.assertGreater(inspected["width"] * inspected["height"], 1536 * 1024)
                args = {
                    "source_path": str(source),
                    "output_dir": str(output),
                    "basename": "test",
                    "options": {"max_width": 5000, "max_height": 5000},
                }
                dry = await session.call_tool("prepare_image", {**args, "dry_run": True})
                self.assertFalse(dry.is_error)
                self.assertFalse(output.exists())
                prepared = await session.call_tool("prepare_image", args)
                self.assertFalse(prepared.is_error)
                for extension in ("jpg", "webp"):
                    with Image.open(output / f"test.{extension}") as image:
                        self.assertEqual(image.size, (inspected["width"], inspected["height"]))
                sidecar = json.loads((output / "test.json").read_text(encoding="utf-8"))
                self.assertEqual(sidecar["metadata"]["license"], "")
                self.assertEqual(sidecar["raw_development"]["decoder"], "rawpy/LibRaw")
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), original_hash)


if __name__ == "__main__":
    unittest.main()
