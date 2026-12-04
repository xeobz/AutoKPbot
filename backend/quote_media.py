"""Private files shared by the quote bot and presentation renderer."""

import io
import re
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps


MEDIA_DIR = Path(__file__).parent / "client_media" / "quote_photos"
PREFIX = "quote-photo:"
MAX_PHOTOS = 24


def photo_path(reference: str) -> Path | None:
    if not reference.startswith(PREFIX):
        return None
    name = reference[len(PREFIX):]
    if re.fullmatch(r"[a-f0-9]{32}", name):
        return MEDIA_DIR / f"{name}.jpg"
    return None


def save_photo(data: bytes) -> str:
    reference = PREFIX + uuid4().hex
    path = photo_path(reference)
    with Image.open(io.BytesIO(data)) as source:
        if source.width * source.height > 24_000_000:
            raise ValueError("Слишком большое разрешение фотографии")
        image = ImageOps.exif_transpose(source).convert("RGBA")
    image.thumbnail((2000, 2000))
    background = Image.new("RGB", image.size, "white")
    background.paste(image, mask=image.getchannel("A"))
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    background.save(path, "JPEG", quality=90, optimize=True)
    return reference
