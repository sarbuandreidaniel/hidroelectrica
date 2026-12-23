"""The submission window is shown in a calendar."""

import pytest

CALENDAR = "calendar.hidroelectrica_meter_reading_window"


async def _events(hass, entry, start, end):
    result = await hass.services.async_call(
        "calendar", "get_events",
        {"entity_id": CALENDAR, "start_date_time": start, "end_date_time": end},
        blocking=True, return_response=True,
    )
    return [(e["start"], e["end"]) for e in result[CALENDAR]["events"]]


@pytest.mark.parametrize(
    ("window", "now", "state", "expected"),
    [
        (("22/10/2026", "26/10/2026"), "2026-10-20", "off", [("2026-10-22", "2026-10-27")]),
        (("22/10/2026", "26/10/2026"), "2026-10-26", "on", [("2026-10-22", "2026-10-27")]),
        # The portal already moved the opening date to the next cycle
        (("22/11/2026", "26/10/2026"), "2026-10-26", "on",
         [("2026-10-22", "2026-10-27"), ("2026-11-22", "2026-11-23")]),
        (("22/11/2026", "26/10/2026"), "2026-10-28", "off",
         [("2026-10-22", "2026-10-27"), ("2026-11-22", "2026-11-23")]),
        ((None, None), "2026-10-26", "off", []),
    ],
)
async def test_calendar(hass, portal, entry, freezer, window, now, state, expected):
    await hass.config.async_set_time_zone("Europe/Bucharest")
    freezer.move_to(f"{now} 12:00:00+00:00")
    portal.window = dict(zip(("open_date", "close_date"), window, strict=True))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(CALENDAR).state == state
    assert await _events(hass, entry, "2026-10-01 00:00:00", "2026-12-01 00:00:00") == expected
    assert await _events(hass, entry, "2026-12-01 00:00:00", "2026-12-31 00:00:00") == []
