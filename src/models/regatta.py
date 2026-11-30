import csv
import re
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

DocumentCategory = Literal["NOR", "SI", "AMENDMENT", "OTHER"]
DEFAULT_PROVIDER = "yachtscoring"


def sanitize_filename(name: str) -> str:
    """Sanitize a string to be a safe filename or directory slug."""
    cleaned = re.sub(r'[\\/*?:"<>|#()\r\n\t]+', "", name)
    cleaned = re.sub(r"\s+", "_", cleaned.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._")
    return cleaned or "document"


def classify_document(title: str) -> DocumentCategory:
    """Classify a YachtScoring document title into NOR, SI, AMENDMENT, or OTHER."""
    lower = title.lower()
    if "amend" in lower or "addendum" in lower or "change" in lower:
        return "AMENDMENT"
    if "notice of race" in lower or re.search(r"\bnor\b", lower):
        return "NOR"
    if "sailing instruction" in lower or re.search(r"\bsis?\b", lower):
        return "SI"
    return "OTHER"


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class RegattaInput(BaseModel):
    regatta_id: str
    name: str
    provider: str = DEFAULT_PROVIDER
    url: str | None = None
    boat_class: str | None = None
    boat_name: str | None = None

    @field_validator("provider", mode="before")
    @classmethod
    def validate_provider(cls, v: str | None) -> str:
        if v is None:
            return DEFAULT_PROVIDER
        cleaned = str(v).strip().lower()
        return cleaned or DEFAULT_PROVIDER

    @field_validator("regatta_id")
    @classmethod
    def strip_regatta_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("regatta_id must not be empty")
        return cleaned

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("regatta name must not be empty")
        return cleaned

    @field_validator("url", "boat_class", "boat_name", mode="before")
    @classmethod
    def validate_optional_strings(cls, v: str | None) -> str | None:
        return _clean_optional(v)

    @model_validator(mode="after")
    def validate_id_for_provider(self) -> "RegattaInput":
        if self.provider == "yachtscoring" and not self.regatta_id.isdigit():
            raise ValueError(f"regatta_id must contain only digits, got '{self.regatta_id}'")
        return self

    @computed_field
    @property
    def slug(self) -> str:
        return f"{sanitize_filename(self.regatta_id)}_{sanitize_filename(self.name)}"


class EventDocument(BaseModel):
    title: str
    safe_stem: str = ""
    category: DocumentCategory
    source_url: str
    pdf_path: Path | None = None
    md_path: Path | None = None


class RegattaExtractionResult(BaseModel):
    regatta: RegattaInput
    documents: list[EventDocument] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


def load_regattas_from_csv(csv_path: Path) -> list[RegattaInput]:
    """Read and validate regatta rows from a UTF-8 CSV file.

    Required columns: regatta_id, name.
    Optional columns: provider, url, boat_class, boat_name.
    """
    regattas: list[RegattaInput] = []
    with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError("CSV must contain 'regatta_id' and 'name' header columns")
        normalized_fields = {name.strip() for name in reader.fieldnames if name}
        if not {"regatta_id", "name"}.issubset(normalized_fields):
            raise ValueError("CSV must contain 'regatta_id' and 'name' header columns")
        for row in reader:
            cleaned_row = {
                (k.strip() if k else ""): (v if v is not None else "")
                for k, v in row.items()
            }
            if not any(v.strip() for v in cleaned_row.values()):
                continue
            regattas.append(
                RegattaInput(
                    regatta_id=cleaned_row["regatta_id"],
                    name=cleaned_row["name"],
                    provider=cleaned_row.get("provider") or DEFAULT_PROVIDER,
                    url=cleaned_row.get("url"),
                    boat_class=cleaned_row.get("boat_class"),
                    boat_name=cleaned_row.get("boat_name"),
                )
            )
    return regattas
