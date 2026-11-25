"""The text of a document, from the file itself or from the Markdown it was converted to."""

from __future__ import annotations

import re
from pathlib import Path

from app.conversion.backends import clean_converted_markdown
from app.handlers.registry import is_plain_text
from app.models import FileRecord

# Docling leaves "<!-- image -->" where a picture was; it's noise in an edit.
_IMAGE_PLACEHOLDER = re.compile(r"<!--\s*image\s*-->\n*")


def load_source_text(file_record: FileRecord, data_dir: str) -> str:
    """The text of an uploaded file: the file itself if it is text, otherwise
    the Markdown it was converted to when it was ingested."""
    path = Path(file_record.path)
    if is_plain_text(file_record.mime_type, path.name):
        return path.read_text(encoding="utf-8", errors="replace")

    converted = (Path(data_dir) / "converted" / path.relative_to(Path(data_dir) / "raw")).with_suffix(".md")
    if not converted.exists():
        raise FileNotFoundError("it hasn't finished processing yet, try again in a moment")
    text = converted.read_text(encoding="utf-8", errors="replace")
    # files converted before the cleanup existed still carry the junk
    return clean_converted_markdown(_IMAGE_PLACEHOLDER.sub("", text))
