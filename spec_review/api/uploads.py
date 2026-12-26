"""Names for uploaded files and packages: what a visitor calls a file never becomes a path."""

import re
from pathlib import Path

MAX_NAME = 100  # characters of an uploaded file name kept, before ".pdf"


def safe_name(name: str) -> str:
    """A file name with no path parts, only [A-Za-z0-9._-], no leading dots, and a lowercase .pdf suffix."""
    base = re.split(r"[\\/]", name)[-1]
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    stem = clean[:-4] if clean.lower().endswith(".pdf") else clean
    return f"{stem[:MAX_NAME] or 'file'}.pdf"


def unique_path(folder: Path, name: str) -> Path:
    """Spec (1).pdf and Spec [1].pdf share a safe name; the second becomes Spec__1__2.pdf instead of overwriting. So does
    spec.pdf after Spec.pdf, because the file may move on to a disk that cannot tell them apart, like the hosted share."""
    taken = {p.name.lower() for p in folder.iterdir()} if folder.is_dir() else set()
    found, n = name, 1
    while found.lower() in taken:
        n += 1
        found = f"{name[:-4]}_{n}.pdf"
    return folder / found


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "_", text.lower()).strip("._") or "package"
