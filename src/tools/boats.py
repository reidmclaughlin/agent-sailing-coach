import json
import re
from pathlib import Path

from src.models.boat import BoatConfig
from src.models.regatta import sanitize_filename

DEFAULT_BOATS_DIR = Path("boats")
BOAT_CONFIG_FILENAME = "config.json"


def normalize_alnum(value: str) -> str:
    """Fold a boat name or boat class into lowercase alphanumeric characters for fuzzy matching."""
    return re.sub(r"[^a-z0-9]+", "", (value or "").strip().lower())


def boat_folder_slug(boat_name: str, boat_class: str | None = None, include_class: bool = False) -> str:
    """Build a safe lowercase directory slug under boats/."""
    name_slug = sanitize_filename(boat_name).lower()
    if include_class and boat_class:
        cls_slug = sanitize_filename(boat_class).lower()
        return f"{cls_slug}_{name_slug}"
    return name_slug


def discover_boat_configs(boats_dir: Path = DEFAULT_BOATS_DIR) -> tuple[list[tuple[Path, BoatConfig]], list[str]]:
    """Discover and validate all `boats/<boat_slug>/config.json` files.

    Ignores dot-prefixed and underscore-prefixed subdirectories (e.g., `_template`, `_cache`).
    Returns `(configs, warnings)`.
    """
    if not boats_dir.exists() or not boats_dir.is_dir():
        return [], []

    configs: list[tuple[Path, BoatConfig]] = []
    warnings: list[str] = []

    for child in sorted(boats_dir.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith(".") or child.name.startswith("_"):
            continue
        config_path = child / BOAT_CONFIG_FILENAME
        if not config_path.exists() or not config_path.is_file():
            continue
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            cfg = BoatConfig.model_validate(raw)
            configs.append((config_path, cfg))
        except Exception as exc:
            warnings.append(f"Failed to load boat config '{config_path}': {exc}")

    return configs, warnings


def resolve_boat_config(
    boat_name: str | None,
    boat_class: str | None = None,
    boats_dir: Path = DEFAULT_BOATS_DIR,
) -> tuple[BoatConfig | None, Path | None, list[str]]:
    """Link a regatta's `(boat_name, boat_class)` to its boat configuration under `boats/`.

    Strict linking rule:
      - If `boat_name` is None or blank, returns `(None, None, [])` without warnings.
      - If `boat_name` is defined, matches on normalized alphanumeric `boat_name` and (when
        `boat_class` is provided) normalized `boat_class`.
      - If no matching boat configuration exists, returns `(None, None, [warning])` so the
        briefing degrades gracefully.
    """
    cleaned_name = (boat_name or "").strip()
    if not cleaned_name:
        return None, None, []

    norm_name = normalize_alnum(cleaned_name)
    norm_class = normalize_alnum(boat_class or "")

    configs, load_warnings = discover_boat_configs(boats_dir)
    warnings = list(load_warnings)

    name_matches: list[tuple[Path, BoatConfig]] = [
        (path, cfg) for path, cfg in configs if normalize_alnum(cfg.boat_name) == norm_name
    ]

    if not name_matches:
        class_hint = f" ({boat_class})" if boat_class else ""
        warnings.append(
            f"No boat configuration found in '{boats_dir}' for boat '{cleaned_name}'{class_hint}. "
            f"Create one with `python src/manage_boats.py init --boat-name \"{cleaned_name}\" "
            f"--boat-class \"{boat_class or 'CLASS'}\" --tuning-pdf <path.pdf>`."
        )
        return None, None, warnings

    if norm_class:
        exact_class_matches = [
            (path, cfg)
            for path, cfg in name_matches
            if normalize_alnum(cfg.boat_class) == norm_class
        ]
        if exact_class_matches:
            path, cfg = exact_class_matches[0]
            if len(exact_class_matches) > 1:
                warnings.append(
                    f"Multiple boat configs matched '{cleaned_name}' ({boat_class}); using '{path}'."
                )
            return cfg, path, warnings

        available_classes = ", ".join(sorted({cfg.boat_class for _, cfg in name_matches}))
        warnings.append(
            f"Boat '{cleaned_name}' is configured for class(es) [{available_classes}] in '{boats_dir}', "
            f"which does not match regatta boat_class '{boat_class}'. Boat config was not linked."
        )
        return None, None, warnings

    path, cfg = name_matches[0]
    if len(name_matches) > 1:
        warnings.append(
            f"Multiple boat configs matched '{cleaned_name}' across classes; using '{path}'. "
            "Specify boat_class in regattas.csv to disambiguate."
        )
    return cfg, path, warnings


def resolve_tuning_guide_pdf_path(
    config: BoatConfig,
    config_path: Path | None = None,
    project_root: Path | None = None,
) -> Path | None:
    """Resolve `config.tuning_guide.pdf_path` relative to boat dir, project root, or absolute path."""
    if config.tuning_guide is None or not config.tuning_guide.pdf_path:
        return None

    raw = Path(config.tuning_guide.pdf_path)
    if raw.is_absolute():
        return raw if raw.exists() else None

    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path.parent / raw)
    root = project_root or Path(__file__).resolve().parent.parent.parent
    candidates.append(root / raw)
    candidates.append(Path.cwd() / raw)

    for cand in candidates:
        if cand.exists() and cand.is_file():
            return cand.resolve()
    return None
