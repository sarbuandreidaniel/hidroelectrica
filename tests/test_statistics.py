"""Past meter readings end up in long-term statistics."""

from datetime import date, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.hidroelectrica.statistics import build_statistics

STAT = "hidroelectrica:8000000001_index_consumed"


def test_meter_replacement_does_not_reduce_sum():
    rows = build_statistics([(date(2025, 1, 1), 900), (date(2025, 2, 1), 950), (date(2025, 3, 1), 5)])
    assert [(r["state"], r["sum"]) for r in rows] == [(900, 0), (950, 50), (5, 50)]


async def test_graph_covers_more_than_a_year(hass, portal, entry, caplog):
    await hass.config.async_set_time_zone("Europe/Bucharest")
    portal.index_history = [
        {"Registers": "1.8.0", "Date": f"25/{m:02}/{y}", "Index": 1000 + 100 * i}
        for i, (y, m) in enumerate((y, m) for y in (2024, 2025) for m in range(1, 13))
    ] + [{"Registers": "1.8.0", "Date": "bad", "Index": None}]
    await hass.config_entries.async_setup(entry.entry_id)
    await async_wait_recording_done(hass)

    async def fetch():
        return (
            await get_instance(hass).async_add_executor_job(
                statistics_during_period, hass,
                dt_util.as_utc(dt_util.parse_datetime("2023-12-01T00:00:00+02:00")),
                None, {STAT}, "month", None, {"state", "change"},
            )
        )[STAT]

    rows = await fetch()
    assert [r["state"] for r in rows] == [1000 + 100 * i for i in range(24)]
    assert [r["change"] for r in rows][1:] == [100] * 23
    assert timedelta(seconds=rows[-1]["start"] - rows[0]["start"]) > timedelta(days=365)

    # A new reading is appended; earlier ones are not duplicated
    portal.index_history.append({"Registers": "1.8.0", "Date": "25/01/2026", "Index": 3400})
    await entry.runtime_data.async_refresh()
    await async_wait_recording_done(hass)
    assert [r["state"] for r in await fetch()][-2:] == [3300, 3400]
    assert len(await fetch()) == 25
    assert "Could not import" not in caplog.text
    assert "deprecated" not in caplog.text.lower()
