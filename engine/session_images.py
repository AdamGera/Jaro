"""Private image attachments for saved sessions."""
from base64 import b64decode
from contextlib import suppress
import os
from pathlib import Path
import shutil
import struct
from tempfile import NamedTemporaryFile
from time import time
from uuid import UUID, uuid4

import meeting_retention
from annotation_assets import KEYFRAME_KINDS, KEYFRAME_SIZE, annotation_png

MAX_BYTES = 512 * 1024
MAX_IMAGES = 16
MAX_IMAGE_EXPORT = 5 * 1024 * 1024
MAX_CROP_BASE64 = ((MAX_BYTES + 2) // 3) * 4
# A composite also has to fit the native bridge's 4 MiB request line after base64.
MAX_COMPOSITION_BYTES = 5 * MAX_BYTES
MAX_COMPOSITION_BASE64 = ((MAX_COMPOSITION_BYTES + 2) // 3) * 4
PREVIEW_LIFETIME_SECONDS = 24 * 60 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS screenshots (
    id TEXT PRIMARY KEY,
    created INTEGER NOT NULL,
    image BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS screenshots_history ON screenshots(created DESC, id DESC);
CREATE TABLE IF NOT EXISTS session_images (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    image BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS session_images_owner ON session_images(session_id);
"""


def image_export_name(data, mime):
    if not 0 < len(data) <= MAX_IMAGE_EXPORT:
        raise ValueError("The image exceeds the export size limit.")
    if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        if 0 < width <= 1600 and 0 < height <= 1600:
            return "Jaro image.png"
    if mime == "image/jpeg" and len(data) <= MAX_BYTES and valid_jpeg(data):
        return "Jaro image.jpg"
    raise ValueError("Jaro could not export this image.")


def image_for_export(library, key, *, image_id=None, frame=None, crop=None, composition=None):
    """Read one saved image or a PNG rendered by the session gallery."""
    if sum(source is not None for source in (image_id, frame, crop, composition)) != 1:
        raise ValueError("Choose a single image to save.")
    if image_id is not None:
        with library.connection() as db:
            identifier = str(UUID(image_id))
            data = screenshot(db, key) if key == identifier else get(db, key, identifier)
        if data is None:
            raise ValueError("The selected image is no longer available.")
        return image_export_name(data, "image/jpeg"), data
    if frame is not None:
        if frame not in KEYFRAME_KINDS:
            raise ValueError("Choose a saved capture image.")
        path, mime = library.annotation_asset(key, frame)
        data = annotation_png(path, frame, KEYFRAME_SIZE).read_bytes()
        return image_export_name(data, mime), data
    if composition is not None:
        if not library.exists(key):
            with library.connection() as db:
                if not db.execute("SELECT 1 FROM screenshots WHERE id=?", (key,)).fetchone():
                    raise ValueError("The session is no longer available.")
        encoded, limit, encoded_limit = composition, MAX_COMPOSITION_BYTES, MAX_COMPOSITION_BASE64
    else:
        library.annotation_asset(key, "contact-sheet")
        encoded, limit, encoded_limit = crop, MAX_BYTES, MAX_CROP_BASE64
    if not isinstance(encoded, str) or len(encoded) > encoded_limit:
        raise ValueError("The image exceeds the export size limit.")
    try:
        data = b64decode(encoded, validate=True)
    except ValueError as error:
        raise ValueError("Jaro could not export this image.") from error
    if len(data) > limit:
        raise ValueError("The image exceeds the export size limit.")
    name = image_export_name(data, "image/png")
    return ("Jaro composition.png" if composition is not None else name), data


def image_for_reveal(library, key, *, image_id=None, frame=None, crop=None, composition=None):
    """Select an original PNG, or stage a private file for an image stored without one."""
    if composition is not None or sum(value is not None for value in (image_id, frame, crop)) != 1:
        raise ValueError("Choose a saved image to show in its folder.")
    if frame is not None:
        if frame not in KEYFRAME_KINDS:
            raise ValueError("Choose a saved capture image.")
        path, _ = library.annotation_asset(key, frame)
        if path.parent.is_symlink() or path.parent.is_junction():
            raise OSError("The saved image folder is unavailable.")
        return annotation_png(path, frame, KEYFRAME_SIZE).absolute(), False
    name, data = image_for_export(library, key, image_id=image_id, crop=crop)
    return stage_image_preview(library.root, name, data), True


def image_export_roots(library):
    with library.connection() as db:
        locations = db.execute("SELECT folder FROM annotation_locations").fetchall()
    return (library.root, *(Path(location[0]) for location in locations))


def save_image_copy(destination, data, *protected):
    parent = destination.parent.resolve()
    destination = parent / destination.name
    if destination.is_symlink() or any(parent.is_relative_to(folder.resolve()) for folder in protected):
        raise ValueError("Choose an export destination outside the session library.")
    with NamedTemporaryFile(dir=destination.parent, prefix=".jaro-image-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def stage_image_preview(root, name, data):
    previews = root / ".image-previews"
    previews.mkdir(mode=0o700, exist_ok=True)
    if previews.is_symlink() or previews.is_junction():
        raise OSError("The image preview folder is unavailable.")
    file = NamedTemporaryFile(dir=previews, prefix="Jaro image ", suffix=Path(name).suffix, delete=False)
    path = Path(file.name)
    try:
        with file:
            file.write(data)
    except OSError:
        with suppress(OSError):
            path.unlink()
        raise
    return path.absolute()


def expire_image_previews(root):
    previews = root / ".image-previews"
    with suppress(OSError):
        if previews.is_symlink() or previews.is_junction() or not previews.is_dir():
            return
        cutoff = time() - PREVIEW_LIFETIME_SECONDS
        for path in previews.glob("Jaro image *"):
            if path.suffix not in (".png", ".jpg"):
                continue
            with suppress(OSError):
                if not path.is_symlink() and path.is_file() and path.stat().st_mtime <= cutoff:
                    path.unlink()


def jpeg_dimensions(image):
    """Read the dimensions of a baseline or progressive JPEG frame."""
    if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
        return None
    position = 2
    while position + 4 <= len(image) and image[position] == 0xff:
        marker = image[position + 1]
        size = int.from_bytes(image[position + 2:position + 4], "big")
        if size < 2 or position + 2 + size > len(image):
            return None
        if marker in (0xc0, 0xc2):
            if size < 11:
                return None
            height = int.from_bytes(image[position + 5:position + 7], "big")
            width = int.from_bytes(image[position + 7:position + 9], "big")
            return (width, height) if width and height else None
        if marker == 0xda:
            return None
        position += 2 + size
    return None


def valid_jpeg(image):
    dimensions = jpeg_dimensions(image)
    return dimensions is not None and all(edge <= 1600 for edge in dimensions)


def screenshot_asset(identifier, created):
    return {"id": identifier, "created": created, "url": f"/api/screenshots/{identifier}"}


def add_screenshot(db, image):
    if len(image) > MAX_BYTES or not valid_jpeg(image):
        raise ValueError("Choose a supported image up to 512 KB after compression.")
    identifier, created = str(uuid4()), int(time() * 1000)
    db.execute("INSERT INTO screenshots VALUES(?, ?, ?)", (identifier, created, image))
    return screenshot_asset(identifier, created)


def screenshot(db, identifier):
    row = db.execute("SELECT image FROM screenshots WHERE id=?", (identifier,)).fetchone()
    return row[0] if row else None


def list_images(db, key):
    source = meeting_retention.readable_source(db)
    return [{"id": identifier, "url": f"/api/sessions/{key}/images/{identifier}"}
            for identifier, in db.execute(
                f"""SELECT i.id FROM session_images i JOIN {source} s ON s.id=i.session_id
                    WHERE i.session_id=? ORDER BY i.rowid""", (key,))]


def add(db, key, image):
    if len(image) > MAX_BYTES or not valid_jpeg(image):
        raise ValueError("Choose a supported image up to 512 KB after compression.")
    source = meeting_retention.readable_source(db)
    if not db.execute(f"SELECT 1 FROM {source} WHERE id=? AND status IN ('complete','interrupted')", (key,)).fetchone():
        return None
    count = db.execute("SELECT count(*) FROM session_images WHERE session_id=?", (key,)).fetchone()[0]
    if count >= MAX_IMAGES:
        raise ValueError(f"Each recording can have up to {MAX_IMAGES} images.")
    identifier = str(uuid4())
    db.execute("INSERT INTO session_images VALUES(?, ?, ?)", (identifier, key, image))
    return {"id": identifier, "url": f"/api/sessions/{key}/images/{identifier}"}


def get(db, key, identifier):
    source = meeting_retention.readable_source(db)
    row = db.execute(f"""SELECT i.image FROM session_images i JOIN {source} s ON s.id=i.session_id
                         WHERE i.session_id=? AND i.id=?""", (key, identifier)).fetchone()
    return row["image"] if row else None


def handoff_folder(folder: Path):
    images = folder / ".agent-images"
    if folder.is_symlink() or images.is_symlink():
        raise OSError("The saved image folder is unavailable.")
    return images


def handoff_file(folder: Path, identifier: str):
    return handoff_folder(folder) / f"{UUID(identifier)}.jpg"


def export_for_agent(folder: Path, identifier: str, image: bytes):
    target = handoff_file(folder, identifier)
    folder.mkdir(mode=0o700, exist_ok=True)
    target.parent.mkdir(mode=0o700, exist_ok=True)
    output = NamedTemporaryFile(dir=target.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(image)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target.absolute()


def clear_handoff_files(folder: Path):
    images = handoff_folder(folder)
    if images.exists():
        shutil.rmtree(images)
