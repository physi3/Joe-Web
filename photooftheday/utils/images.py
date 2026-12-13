"""Shared image derivative and URL helpers.

Saved user photographs shown by the site should use one of the named variants
below. Keeping the sizes here makes image policy easy to extend without
scattering Pillow calls, cache paths or dimensions through views. Temporary
upload previews intentionally remain direct storage URLs because they are
short-lived and do not benefit from derivative caching.
"""

from dataclasses import dataclass
import hashlib
from io import BytesIO

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.urls import reverse
from PIL import Image, ImageOps, UnidentifiedImageError


DERIVATIVE_VERSION = "photo-image-v2"


@dataclass(frozen=True)
class ImageVariant:
    """A named output profile for a photograph."""

    width: int
    height: int
    crop: bool = False
    quality: int = 82


# Add a profile here when a new presentation needs a different resolution.
# ``crop`` is reserved for fixed-shape UI such as circular map markers.
IMAGE_VARIANTS = {
    "marker": ImageVariant(96, 96, crop=True),
    "tiny": ImageVariant(240, 240, crop=True),
    "card": ImageVariant(640, 480),
    "large": ImageVariant(1280, 960),
    "display": ImageVariant(1920, 1440, quality=86),
    "email": ImageVariant(480, 360, quality=78),
}


class UnknownImageVariant(ValueError):
    """Raised when a caller asks for a profile that is not registered."""


class ImageSourceError(OSError):
    """Raised when a stored photograph cannot be opened or converted."""


class ImageDerivativeError(ImageSourceError):
    """Raised when a source cannot be converted to a named derivative."""


def get_variant(name: str) -> ImageVariant:
    try:
        return IMAGE_VARIANTS[name]
    except KeyError as exc:
        raise UnknownImageVariant(name) from exc


def _source_name(source) -> str:
    name = getattr(source, "name", source)
    if not name:
        raise ImageDerivativeError("Image source has no stored filename")
    return str(name)


def derivative_name(source, variant: str) -> str:
    """Return the stable storage key for one source/variant pair."""

    get_variant(variant)
    source_name = _source_name(source)
    digest = hashlib.sha256(
        f"{DERIVATIVE_VERSION}:{source_name}:{variant}".encode("utf-8")
    ).hexdigest()
    return f"photooftheday/image-derivatives/{digest[:2]}/{digest}.jpg"


def _open_source(source):
    if hasattr(source, "open"):
        return source.open("rb")
    return default_storage.open(_source_name(source), "rb")


def open_original(source):
    """Open the untouched source photograph from its configured storage."""

    try:
        return _open_source(source)
    except (OSError, ValueError) as exc:
        raise ImageSourceError("Photograph could not be opened") from exc


def _build_derivative(source, variant: str) -> bytes:
    profile = get_variant(variant)
    try:
        with _open_source(source) as source_file:
            with Image.open(source_file) as original:
                image = ImageOps.exif_transpose(original).convert("RGB")
                if profile.crop:
                    image = ImageOps.fit(
                        image,
                        (profile.width, profile.height),
                        method=Image.Resampling.LANCZOS,
                    )
                else:
                    image.thumbnail(
                        (profile.width, profile.height), Image.Resampling.LANCZOS
                    )
                output = BytesIO()
                image.save(
                    output,
                    "JPEG",
                    quality=profile.quality,
                    optimize=True,
                )
                return output.getvalue()
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ImageDerivativeError("Photograph could not be converted") from exc


def open_derivative(source, variant: str):
    """Return ``(file_object, storage_name)`` for a cached derivative.

    The derivative is created only on the first request. The caller owns the
    returned file object and can pass it directly to Django's FileResponse.
    """

    storage = getattr(source, "storage", default_storage)
    name = derivative_name(source, variant)
    if not storage.exists(name):
        content = _build_derivative(source, variant)
        try:
            storage.save(name, ContentFile(content))
        except OSError:
            # A read-only backend can still serve this request from memory.
            return BytesIO(content), name
    return storage.open(name, "rb"), name


def variant_url(request, photo_id: int, variant: str) -> str:
    """Build the authenticated URL for a stored PhotoSubmission image."""

    get_variant(variant)
    path = reverse("photo_image", kwargs={"photo_id": photo_id, "variant": variant})
    return request.build_absolute_uri(path) if request else path


def original_url(request, photo_id: int) -> str:
    """Build the authenticated URL for the untouched source photograph."""

    path = reverse("photo_original", kwargs={"photo_id": photo_id})
    return request.build_absolute_uri(path) if request else path
