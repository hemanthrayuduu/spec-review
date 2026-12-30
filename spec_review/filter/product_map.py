"""The company's product lines and the words and section numbers that belong to each (product_map.yaml)."""

import re
from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from spec_review.segment.paths import section_key

MAP_FILE = "product_map.yaml"


class ProductLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    section_prefixes: list[str] = []
    keywords: list[str] = []


class ProductMap(BaseModel):
    product_lines: dict[str, ProductLine]
    always_include: ProductLine
    permits: ProductLine


class PackMap(BaseModel):
    """A company pack's product_map.yaml: its own product lines and the spec sections they appear in."""
    model_config = ConfigDict(extra="forbid")

    product_lines: dict[str, ProductLine] = Field(min_length=1)


def load_product_map(path: Path = Path(__file__).parent / MAP_FILE) -> ProductMap:
    return ProductMap.model_validate(yaml.safe_load(path.read_text()))


def product_map_for(knowledge_dir: Path) -> ProductMap:
    """The built-in map, with the product lines of the company's own map when its pack has one. The sections every
    supplier reads, and the permit rules, stay the same for all."""
    path = knowledge_dir / MAP_FILE
    if not path.is_file():
        return load_product_map()
    try:
        own = PackMap.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (ValidationError, yaml.YAMLError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return load_product_map().model_copy(update={"product_lines": own.product_lines})


@cache
def keyword_re(keyword: str) -> re.Pattern[str]:
    """Whole words, any case, any spacing, with an optional plural: 'band screen' matches 'BAND SCREENS'."""
    words = r"\s+".join(re.escape(w) for w in keyword.split())
    return re.compile(rf"\b{words}(?:s|es)?\b", re.IGNORECASE)


def first_hit(keywords: list[str], text: str) -> str | None:
    return next((k for k in keywords if keyword_re(k).search(text)), None)


def lines_named(text: str, pmap: ProductMap) -> list[str]:
    """The product lines a text names, in the map's order."""
    return [line for line, pl in pmap.product_lines.items() if first_hit(pl.keywords, text)]


def prefix_lines(key: str, pmap: ProductMap) -> list[tuple[str, str]]:
    return [(p, line) for line, pl in pmap.product_lines.items() for p in pl.section_prefixes
            if key.startswith(section_key(p))]
