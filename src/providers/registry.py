from src.providers.base import RegattaProvider
from src.providers.manual import ManualProvider
from src.providers.yachtscoring import YachtScoringProvider

_PROVIDER_REGISTRY: dict[str, type[RegattaProvider]] = {
    "local": ManualProvider,
    "manual": ManualProvider,
    "yachtscoring": YachtScoringProvider,
}


def register_provider(name: str, provider_cls: type[RegattaProvider]) -> None:
    """Register an additional regatta management provider (e.g., regattanetwork, clubspot)."""
    _PROVIDER_REGISTRY[name.strip().lower()] = provider_cls


def list_supported_providers() -> list[str]:
    """Return sorted list of currently supported regatta management provider keys."""
    return sorted(_PROVIDER_REGISTRY.keys())


def get_provider(name: str) -> RegattaProvider:
    """Instantiate a registered RegattaProvider by name."""
    key = (name or "yachtscoring").strip().lower()
    provider_cls = _PROVIDER_REGISTRY.get(key)
    if provider_cls is None:
        supported = ", ".join(list_supported_providers())
        raise ValueError(
            f"Unsupported regatta provider '{name}'. Supported providers: {supported}. "
            "Implement RegattaProvider in src/providers/ and register it via register_provider()."
        )
    return provider_cls()
