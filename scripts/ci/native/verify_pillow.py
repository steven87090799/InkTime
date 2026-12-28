"""Run the upstream ImageMath regression in a fresh interpreter after installation."""
from pathlib import Path
import sys

from PIL import Image, ImageMath, _imagingmath, __version__

if __version__ != "13.0.0" or Path(_imagingmath.__file__).read_bytes() != Path(sys.argv[1]).read_bytes():
    raise RuntimeError("Expected the rebuilt Pillow 13.0.0 ImageMath extension")
left = Image.new("I", (1, 1), -(2**31))
right = Image.new("I", (1, 1), -1)
quotient = ImageMath.lambda_eval(lambda images: images["a"] / images["b"], a=left, b=right)
remainder = ImageMath.lambda_eval(lambda images: images["a"] % images["b"], a=left, b=right)
if quotient.getpixel((0, 0)) != -(2**31) or remainder.getpixel((0, 0)) != 0:
    raise RuntimeError("Pillow upstream regression failed")
print("Verified Pillow ImageMath backport f1d7ae17507a9131ee5f7599dd045a6ef4d40e08")
