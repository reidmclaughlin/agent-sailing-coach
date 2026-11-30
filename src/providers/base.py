from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

from src.models.briefing import EventPageMetadata, FleetEntriesResult, ResultsExtractionResult
from src.models.regatta import RegattaExtractionResult, RegattaInput


class RegattaProvider(ABC):
    """Abstract interface for regatta management platforms (YachtScoring, Regatta Network, ClubSpot, etc.)."""

    provider_name: str

    @abstractmethod
    def event_url(self, regatta: RegattaInput) -> str:
        """Return the canonical URL for the regatta's main event page."""

    @abstractmethod
    def fetch_event_overview(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> EventPageMetadata:
        """Fetch or load cached overview metadata (title, header text, notices) from the event page."""

    @abstractmethod
    def ensure_documents(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> RegattaExtractionResult:
        """Ensure NOR, Sailing Instructions, and Amendments are available as local Markdown files."""

    @abstractmethod
    def ensure_results(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> ResultsExtractionResult:
        """Fetch or load cached cumulative race results for all divisions."""

    def ensure_fleet_entries(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> FleetEntriesResult:
        """Fetch or load cached scratch sheet / entered boats list (no race scores)."""
        return FleetEntriesResult(
            regatta_id=regatta.regatta_id,
            provider=self.provider_name,
            scratch_sheet_url=self.event_url(regatta),
            extracted_at=datetime.now().astimezone().isoformat(),
            warnings=[f"Scratch sheet entry scraping not implemented for provider '{self.provider_name}'."],
        )
