"""Import the portal's past meter readings into long-term statistics.

Home Assistant only records a sensor from the moment it exists.  The portal
knows the earlier readings, so they are added as external statistics, which can
be shown in a statistics graph card.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time

from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util, slugify

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def build_statistics(entries: list[tuple[date, int]]) -> list[StatisticData]:
    """Return one row per reading date from date-sorted (date, index) entries.

    ``state`` is the meter index and ``sum`` the energy since the first reading.
    A lower index (meter replaced) adds nothing to ``sum``.
    """
    rows: list[StatisticData] = []
    total = 0.0
    previous: int | None = None
    for day, index in sorted(dict(sorted(entries)).items()):
        if previous is not None:
            total += max(0, index - previous)
        previous = index
        start = datetime.combine(day, time.min, dt_util.get_default_time_zone())
        rows.append(StatisticData(start=start, state=float(index), sum=total))
    return rows


@callback
def async_import_index_history(
    hass: HomeAssistant, contract: dict, kind: str, entries: list[tuple[date, int]]
) -> None:
    """Add (or update) the index history of one register of a contract."""
    metadata = {
        "source": DOMAIN,
        "statistic_id": f"{DOMAIN}:{slugify(contract['utility_account_number'])}_index_{kind}",
        "name": f"{contract['name']} index {kind}",
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        "has_mean": False,
        "has_sum": True,
    }
    # Required by recent Home Assistant versions, unknown to older ones
    supported = StatisticMetaData.__annotations__
    if "mean_type" in supported:
        metadata["mean_type"] = 0  # StatisticMeanType.NONE
    if "unit_class" in supported:
        metadata["unit_class"] = "energy"

    async_add_external_statistics(hass, metadata, build_statistics(entries))
