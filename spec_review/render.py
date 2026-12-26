"""Page renders with a pixel budget: a 788-byte PDF can declare a 14,400-pt page, and at 110 dpi that is a
1.45 GB pixmap. The dpi is lowered until the image fits, so a render never needs more than about MAX_PIXELS, and no
side is longer than an image file can be."""

import math

MAX_PIXELS = 25_000_000  # about 100 MB of RGB; a US Letter page at 110 dpi is 1.2 million
MAX_SIDE = 65_500  # pixels, the most a JPEG takes


def dpi_within_budget(width_pt: float, height_pt: float, dpi: int, max_pixels: int | None = None) -> int:
    """dpi, or less if the page at that dpi would be over max_pixels (default MAX_PIXELS, read at call time) or have a
    side over MAX_SIDE."""
    budget = MAX_PIXELS if max_pixels is None else max_pixels
    pixels = (width_pt * dpi / 72.0) * (height_pt * dpi / 72.0)
    side = max(width_pt, height_pt) * dpi / 72.0
    if pixels <= 0:
        return dpi
    fits = min(1.0, math.sqrt(budget / pixels), MAX_SIDE / side)
    return dpi if fits == 1.0 else max(1, math.floor(dpi * fits))  # PyMuPDF takes a whole dpi; floor stays under
