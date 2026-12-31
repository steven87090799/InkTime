from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from PIL import Image

from inktime.app.domain.rendering import DITHER_ALGORITHMS, encode_image, get_display_profile
from inktime.app.domain.rendering.palette import _warm_vivid_c, _waveshare_six_color_index
from inktime.app.domain.rendering.system_presets import DEFAULT_RENDER_DITHER, SYSTEM_PRESETS


def test_warm_vivid_c_matches_the_physically_accepted_official_web_pipeline():
    fixture = json.loads((Path(__file__).parents[1] / "fixtures/warm_vivid_c_official_web.json").read_text())
    image = Image.new("RGB", tuple(fixture["size"]))
    image.putdata([tuple(pixel) for pixel in fixture["source_rgb"]])
    before = image.tobytes()
    encoded = encode_image(image, profile_key="gdep073e01_6c", dither="warm_vivid_c")
    assert encoded.payload.hex() == fixture["indexed4_hex"]
    assert image.tobytes() == before
    assert _warm_vivid_c(Image.new("RGB", (2, 2), "white")).getpixel((0, 0)) == (255, 255, 255)


def test_waveshare_nearest_color_preserves_rgb_distance_and_tie_breaks():
    palette = ((0, 0, 0), (255, 255, 255), (255, 255, 0),
               (255, 0, 0), (0, 0, 255), (0, 255, 0))
    for pixel in itertools.product((0, 63, 64, 127, 128, 191, 192, 255), repeat=3):
        expected = min(range(6), key=lambda i, pixel=pixel: sum((a - b) ** 2 for a, b in zip(pixel, palette[i], strict=True)))
        assert _waveshare_six_color_index(*pixel) == expected


def test_natural_default_preserves_the_warm_and_original_system_presets():
    assert DEFAULT_RENDER_DITHER == "natural_d"
    assert SYSTEM_PRESETS["natural_d"]["settings"]["render.dither"] == "natural_d"
    assert SYSTEM_PRESETS["warm_vivid_c"]["settings"]["render.dither"] == "warm_vivid_c"
    assert SYSTEM_PRESETS["gooddisplay_spectra6"]["settings"]["render.dither"] == "gooddisplay"


def _frozen_full_image_warm_vivid(image):
    """Accepted pre-optimization float64 pipeline; contrast must remain global."""
    import numpy as np
    from PIL import ImageEnhance

    original = np.asarray(image.convert("RGB")).astype(float)
    adjusted = ImageEnhance.Color(image).enhance(1.12)
    adjusted = ImageEnhance.Contrast(adjusted).enhance(1.06)
    adjusted = ImageEnhance.Brightness(adjusted).enhance(1.03)
    working = np.asarray(adjusted).astype(float)
    luminance = original @ np.array([0.2126, 0.7152, 0.0722])
    highlight = np.clip((luminance - 230) / 25, 0, 1)[..., None]
    working = working * (1 - highlight) + original * highlight
    weight = np.clip(luminance / 35, 0, 1) * np.clip((245 - luminance) / 45, 0, 1)
    working[:, :, 0] *= 1 + 0.015 * weight
    working[:, :, 2] *= 1 - 0.035 * weight
    return Image.fromarray(np.clip(np.rint(working), 0, 255).astype("uint8"))


@pytest.mark.parametrize("size", [(1, 1), (7, 63), (9, 64), (11, 65), (97, 131), (480, 800), (800, 480)])
def test_warm_vivid_stripes_preserve_every_accepted_float64_output_pixel(size):
    import numpy as np

    random = np.random.default_rng(20261019)
    pixels = random.integers(0, 256, (size[1], size[0], 3), dtype=np.uint8)
    with Image.fromarray(pixels) as image:
        before = image.tobytes()
        with _frozen_full_image_warm_vivid(image) as expected, _warm_vivid_c(image) as actual:
            assert actual.mode == expected.mode
            assert actual.size == expected.size
            assert actual.tobytes() == expected.tobytes()
        assert image.tobytes() == before


GOODDISPLAY_PALETTE = (
    (0, 0, 0),
    (255, 255, 255),
    (255, 255, 0),
    (255, 0, 0),
    (0, 0, 0),
    (0, 0, 255),
    (0, 255, 0),
)
GOODDISPLAY_CODE_BY_RGB = {
    (0, 0, 0): 0,
    (255, 255, 255): 1,
    (0, 255, 0): 2,
    (0, 0, 255): 3,
    (255, 0, 0): 4,
    (255, 255, 0): 5,
}


def _unpack_indexed4(payload: bytes, pixels: int) -> list[int]:
    return [
        payload[index // 2] >> 4 if index % 2 == 0 else payload[index // 2] & 0x0F for index in range(pixels)
    ]


def _solid_blocks(image: Image.Image, size: int = 4) -> int:
    pixels = image.load()
    return sum(
        all(
            pixels[column, row] == pixels[x, y] for row in range(y, y + size) for column in range(x, x + size)
        )
        for y in range(0, image.height - size + 1, size)
        for x in range(0, image.width - size + 1, size)
    )


def test_six_and_seven_color_profiles_are_packed_as_indexed4():
    image = Image.new("RGB", (480, 800), (240, 110, 20))
    six = encode_image(image, profile_key="gdep073e01_6c", dither="none")
    seven = encode_image(image, profile_key="gdey073d46_7c", dither="none")

    assert len(six.payload) == 192_000
    assert len(seven.payload) == 192_000
    assert max(value >> 4 for value in six.payload) <= 5
    assert set(seven.payload) == {0x66}
    assert get_display_profile("gdey073d46_7c").colors[6].name == "orange"


def test_every_dither_algorithm_is_deterministic_and_uses_only_profile_codes():
    image = Image.new("RGB", (8, 8))
    for y in range(8):
        for x in range(8):
            image.putpixel((x, y), (x * 31, y * 31, (x + y) * 15))

    for algorithm in DITHER_ALGORITHMS:
        first = encode_image(
            image,
            profile_key="gdey073d46_7c",
            dither=algorithm,
            color_distance="oklab",
        )
        second = encode_image(
            image,
            profile_key="gdey073d46_7c",
            dither=algorithm,
            color_distance="oklab",
        )
        assert first.payload == second.payload
        codes = {value >> 4 for value in first.payload} | {value & 0x0F for value in first.payload}
        assert codes <= set(range(7))


@pytest.mark.parametrize("mode", ["warm_vivid_c", "gooddisplay", "photo_smooth"])
def test_text_mask_keeps_vendor_pixels_monochrome(mode):
    image = Image.new("RGB", (4, 4), "red")
    mask = Image.new("L", image.size, 255)
    encoded = encode_image(image, profile_key="gdep073e01_6c", dither=mode, protected_mask=mask)
    assert encoded.payload == bytes(8)
    assert encoded.preview.getpixel((1, 1)) == encoded.palette[0].rgb


def test_gooddisplay_mode_matches_the_vendor_fixed_palette_converter():
    image = Image.new("RGB", (16, 12))
    for y in range(image.height):
        for x in range(image.width):
            image.putpixel((x, y), (x * 17, y * 23, (x + y) * 9))

    palette = Image.new("P", (1, 1))
    flattened = tuple(channel for color in GOODDISPLAY_PALETTE for channel in color)
    palette.putpalette(flattened + (0, 0, 0) * (256 - len(GOODDISPLAY_PALETTE)))
    reference = image.quantize(
        palette=palette,
        dither=Image.Dither.FLOYDSTEINBERG,
    ).convert("RGB")
    encoded = encode_image(image, profile_key="gdep073e01_6c", dither="gooddisplay")

    assert list(encoded.preview.get_flattened_data()) == list(reference.get_flattened_data())
    assert _unpack_indexed4(encoded.payload, image.width * image.height) == [
        GOODDISPLAY_CODE_BY_RGB[pixel] for pixel in reference.get_flattened_data()
    ]
    assert [color.rgb for color in encoded.palette] == [
        (0, 0, 0),
        (255, 255, 255),
        (0, 255, 0),
        (0, 0, 255),
        (255, 0, 0),
        (255, 255, 0),
    ]


def test_photo_smooth_reduces_large_same_color_blocks():
    image = Image.new("RGB", (96, 96))
    for y in range(image.height):
        for x in range(image.width):
            image.putpixel((x, y), (x * 255 // 95, y * 255 // 95, (x + y) * 255 // 190))

    existing = encode_image(
        image,
        profile_key="gdep073e01_6c",
        dither="floyd_steinberg",
        color_distance="oklab",
    )
    optimized = encode_image(
        image,
        profile_key="gdep073e01_6c",
        dither="photo_smooth",
        color_distance="oklab",
    )

    assert _solid_blocks(optimized.preview) < _solid_blocks(existing.preview)
    assert len(optimized.payload) == len(existing.payload)
