"""Bounded, read-only region projection for model image context."""

from io import BytesIO

from PIL import Image, ImageOps

from deerflow.sandbox.download import MAX_IMAGE_BYTES

_MAX_PIXELS = 40_000_000


def crop_image(data: bytes, box: object) -> bytes:
    """Return a PNG region in EXIF-oriented pixel coordinates; never alter the source."""
    if not isinstance(box, list) or len(box) != 4 or any(type(value) is not int for value in box):
        raise ValueError("crop must contain four integer coordinates: left, top, right, bottom")
    left, top, right, bottom = box
    if not (0 <= left < right and 0 <= top < bottom):
        raise ValueError("crop must describe a nonempty rectangle with nonnegative coordinates")
    with Image.open(BytesIO(data)) as source:
        if source.width * source.height > _MAX_PIXELS:
            raise ValueError("image exceeds the 40 megapixel region decoding limit")
        if getattr(source, "is_animated", False):
            raise ValueError("crop requires a still image; select a frame first")
        oriented = ImageOps.exif_transpose(source)
        try:
            if right > oriented.width or bottom > oriented.height:
                raise ValueError(f"crop exceeds the oriented image dimensions {oriented.width}x{oriented.height}")
            with oriented.crop(tuple(box)) as region:
                with BytesIO() as output:
                    if region.mode == "CMYK":
                        with region.convert("RGB") as rgb:
                            rgb.save(output, format="PNG")
                    else:
                        region.save(output, format="PNG")
                    result = output.getvalue()
        finally:
            oriented.close()
    if len(result) > MAX_IMAGE_BYTES:
        raise ValueError("cropped image exceeds the image byte limit")
    return result


def oriented_dimensions(data: bytes) -> list[int]:
    """Read display dimensions without decoding pixels, so agents can choose a crop."""
    with Image.open(BytesIO(data)) as source:
        width, height = source.size
        if source.getexif().get(274) in {5, 6, 7, 8}:
            width, height = height, width
        return [width, height]
