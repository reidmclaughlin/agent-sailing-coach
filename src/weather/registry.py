from src.weather.base import WeatherProvider
from src.weather.openweathermap import OpenWeatherMapOneCall4Provider

_REGISTRY: dict[str, WeatherProvider] = {
    "openweathermap": OpenWeatherMapOneCall4Provider(),
}


def register_weather_provider(name: str, provider: WeatherProvider) -> None:
    """Register a custom WeatherProvider implementation under a lowercase key."""
    key = name.strip().lower()
    if not key:
        raise ValueError("Weather provider name must be non-empty.")
    _REGISTRY[key] = provider


def get_weather_provider(name: str = "openweathermap") -> WeatherProvider:
    """Look up a registered weather provider by name."""
    key = (name or "openweathermap").strip().lower()
    if key not in _REGISTRY:
        supported = ", ".join(sorted(_REGISTRY))
        raise ValueError(f"Unsupported weather provider '{name}'. Supported providers: {supported}")
    return _REGISTRY[key]


def list_weather_providers() -> list[str]:
    """Return sorted names of all registered weather providers."""
    return sorted(_REGISTRY)
