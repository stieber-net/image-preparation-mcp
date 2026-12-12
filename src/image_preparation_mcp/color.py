"""Creative color adjustments for sRGB raster outputs."""

from PIL import Image, ImageEnhance

from .models import ColorAdjustment

_TEMPERATURE_GAIN = 0.2
_TINT_GAIN = 0.15


def _channel_lut(gain: float) -> list[int]:
    return [min(255, round(value * gain)) for value in range(256)]


def _balance(image: Image.Image, adjustment: ColorAdjustment) -> Image.Image:
    temperature = adjustment.temperature / 100 * _TEMPERATURE_GAIN
    tint = adjustment.tint / 100 * _TINT_GAIN
    gains = (1 + temperature + tint, 1 - tint, 1 - temperature + tint)
    channels = image.split()
    adjusted: list[Image.Image] = []
    try:
        for channel, gain in zip(channels, gains, strict=True):
            adjusted.append(channel.point(_channel_lut(gain)))
        return Image.merge("RGB", adjusted)
    finally:
        for channel in (*channels, *adjusted):
            channel.close()


def apply_color_adjustment(image: Image.Image, adjustment: ColorAdjustment) -> Image.Image:
    """Apply the agreed sRGB color controls, preserving any alpha channel."""
    if adjustment.is_neutral:
        return image.copy()

    alpha = image.getchannel("A") if "A" in image.getbands() else None
    result = image.convert("RGB")
    try:
        if adjustment.temperature or adjustment.tint:
            balanced = _balance(result, adjustment)
            result.close()
            result = balanced
        if adjustment.saturation != 100:
            enhanced = ImageEnhance.Color(result).enhance(adjustment.saturation / 100)
            result.close()
            result = enhanced
        if adjustment.brightness != 100:
            enhanced = ImageEnhance.Brightness(result).enhance(adjustment.brightness / 100)
            result.close()
            result = enhanced
        if adjustment.contrast != 100:
            enhanced = ImageEnhance.Contrast(result).enhance(adjustment.contrast / 100)
            result.close()
            result = enhanced
        if alpha is not None:
            result.putalpha(alpha)
        return result
    except Exception:
        result.close()
        raise
    finally:
        if alpha is not None:
            alpha.close()
