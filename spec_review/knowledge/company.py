"""The company a knowledge folder belongs to (public demo, 2026-12-24; a first step toward roadmap plan 3).

A pack is a folder with company.json beside capabilities.csv and past_exceptions.csv, and KNOWLEDGE_DIR selects it.
The folder is one manufacturer's whole knowledge: the reference brochures listed in data/sources.yaml are not part
of it. Its product_map.yaml, if it has one, names the company's product lines and the spec sections they appear in.
The reference folder, data/knowledge, has no company.json and belongs to no company.
"""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

COMPANY_FILE = "company.json"
FICTIONAL = "(fictional demo company)"  # how a made-up company's name ends wherever it is shown


class Company(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    fictional: bool = False
    about: str = ""

    @property
    def letterhead(self) -> str:
        """The name on the letter. A fictional company says so, so a demo letter is never taken for a real bid."""
        return f"{self.name} {FICTIONAL}" if self.fictional else self.name


def load_company(knowledge_dir: Path) -> Company | None:
    path = knowledge_dir / COMPANY_FILE
    if not path.is_file():
        return None
    try:
        return Company.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise ValueError(f"{path}: {exc}") from exc
