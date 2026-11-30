import os
from pathlib import Path


def load_dotenv_file(dotenv_path: Path | None = None) -> dict[str, str]:
    """Load KEY=VALUE and shell-style `export KEY=VALUE` entries from .env without overriding env vars."""
    path = dotenv_path or (Path(__file__).resolve().parent.parent.parent / ".env")
    loaded: dict[str, str] = {}
    if not path.exists():
        return loaded

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
            loaded[key] = value
    return loaded


def get_gemini_api_key(dotenv_path: Path | None = None) -> str:
    """Resolve GEMINI_API_KEY (or GOOGLE_API_KEY) from environment or .env file."""
    load_dotenv_file(dotenv_path)
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Add `GEMINI_API_KEY=...` (or `export GEMINI_API_KEY=...`) "
            "to your .env file or export it in your shell environment."
        )
    return api_key


def get_openweathermap_api_key(dotenv_path: Path | None = None) -> str | None:
    """Resolve OPENWEATHERMAP_API_KEY (or OWM_API_KEY) from environment or .env file.

    Returns None when unconfigured so briefings degrade gracefully with a warning.
    """
    load_dotenv_file(dotenv_path)
    api_key = (
        os.environ.get("OPENWEATHERMAP_API_KEY")
        or os.environ.get("OWM_API_KEY")
        or ""
    ).strip()
    return api_key or None


def get_openweathermap_daily_limit(
    dotenv_path: Path | None = None,
    default_limit: int = 900,
) -> int:
    """Resolve daily OpenWeatherMap call cap (default 900 to keep a buffer under 1,000/day)."""
    load_dotenv_file(dotenv_path)
    raw = (os.environ.get("OPENWEATHERMAP_DAILY_LIMIT") or "").strip()
    if not raw:
        return default_limit
    try:
        parsed = int(raw)
        return max(1, parsed)
    except ValueError:
        return default_limit
