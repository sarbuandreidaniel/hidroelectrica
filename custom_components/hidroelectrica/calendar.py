"""Calendar platform for Hidroelectrica — meter reading submission window."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import HidroelectricaConfigEntry
from .const import DOMAIN
from .coordinator import HidroelectricaCoordinator

_TEXTS = {
    "en": ("Submit Hidroelectrica meter index", "Last day to submit: {}"),
    "ro": ("Transmitere index Hidroelectrica", "Ultima zi de transmitere: {}"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HidroelectricaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one calendar per account (the window is account-level)."""
    async_add_entities(
        [HidroelectricaSubmissionCalendar(entry.runtime_data, entry.entry_id)]
    )


def _month_before(day: date) -> date:
    """Return the same day one month earlier, or that month's last day."""
    last = day.replace(day=1) - timedelta(days=1)
    return last.replace(day=min(day.day, last.day))


class HidroelectricaSubmissionCalendar(
    CoordinatorEntity[HidroelectricaCoordinator], CalendarEntity
):
    """All-day events for the periods in which the index can be submitted."""

    _attr_has_entity_name = True
    _attr_translation_key = "meter_reading_window"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: HidroelectricaCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{entry_id}_meter_reading_window"
        self.entity_id = f"calendar.{DOMAIN}_meter_reading_window"

    def _events(self) -> list[CalendarEvent]:
        """Return the known windows in chronological order."""
        open_date, close_date = self.coordinator.submission_window
        if open_date is None or close_date is None:
            return []
        if open_date <= close_date:
            return [self._make_event(open_date, close_date)]
        # The portal already shows the next opening date next to the current
        # closing date.  Windows are monthly, so the current one opened about a
        # month earlier; the next one's closing date is not published yet.
        return [
            self._make_event(min(_month_before(open_date), close_date), close_date),
            self._make_event(open_date, None),
        ]

    def _make_event(self, first: date, last: date | None) -> CalendarEvent:
        summary, description = _TEXTS.get(self.hass.config.language, _TEXTS["en"])
        return CalendarEvent(
            start=first,
            end=(last or first) + timedelta(days=1),  # exclusive
            summary=summary,
            description=description.format(last.strftime("%d/%m/%Y")) if last else None,
        )

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next window."""
        today = dt_util.now().date()
        return next((e for e in self._events() if e.end > today), None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the windows overlapping the requested period."""
        return [
            event
            for event in self._events()
            if event.start_datetime_local < end_date
            and event.end_datetime_local > start_date
        ]
