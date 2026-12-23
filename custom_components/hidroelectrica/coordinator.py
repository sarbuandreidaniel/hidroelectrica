"""Data update coordinator for Hidroelectrica integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import HidroelectricaAPI
from .auth import HidroelectricaAuth, HidroelectricaServerError
from .const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    REQUEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class HidroelectricaCoordinator(DataUpdateCoordinator[dict]):
    """Fetches and caches data from the iHidro portal."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        )
        self._username: str = config_entry.data[CONF_USERNAME]
        self._password: str = config_entry.data[CONF_PASSWORD]
        self._session: aiohttp.ClientSession | None = None
        self._auth: HidroelectricaAuth | None = None
        self._api: HidroelectricaAPI | None = None
        # The active contract is server-side session state, so polling and meter
        # submission must never interleave their requests.
        self._portal_lock = asyncio.Lock()
        # POD info is stable — cache per contract (keyed by utility_account_number)
        self._pod_info_cache: dict[str, dict] = {}
        # Index history already sent to long-term statistics
        self._imported_index: dict[tuple[str, str], list[tuple[date, int]]] = {}
        # Staged meter values set by number entities, consumed by the submit button
        self.pending_meter_index: dict[str, dict[str, int]] = {}

    @property
    def submission_window(self) -> tuple[date | None, date | None]:
        """Return the (open, close) dates as published by the portal."""
        window = (self.data or {}).get("meter_reading_window") or {}
        return (
            _parse_portal_date(window.get("open_date")),
            _parse_portal_date(window.get("close_date")),
        )

    def is_submission_window_open(self) -> bool:
        """Return True when today falls inside the meter reading submission window.

        The window comes from the portal's hidden ``hdnopendate`` and
        ``hdnclosedate`` fields on the SelfMeterReading page.  Near the end of
        a window the portal already advances ``hdnopendate`` to the next cycle
        while ``hdnclosedate`` still points at the current one (e.g. open
        22/11, close 26/10).  An open date after the close date therefore means
        the current window is open until the close date.
        """
        open_date, close_date = self.submission_window
        if open_date is None or close_date is None:
            return True  # window dates unavailable — don't restrict
        today = dt_util.now().date()
        if open_date > close_date:
            return today <= close_date
        return open_date <= today <= close_date

    # ------------------------------------------------------------------
    # Meter submission
    # ------------------------------------------------------------------

    async def async_submit_meter_reading(
        self, uan: str, address_id: str, meter_entities: list[dict]
    ) -> None:
        """Submit readings for a contract; raise HomeAssistantError on failure."""
        async with self._portal_lock:
            try:
                await self._submit_meter_reading(uan, address_id, meter_entities)
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                raise HomeAssistantError(
                    f"Meter reading submission failed: {err or type(err).__name__}"
                ) from err

    async def _submit_meter_reading(
        self, uan: str, address_id: str, meter_entities: list[dict]
    ) -> None:
        await self._ensure_authenticated()
        # The portal session usually expires between polls.  Check it beforehand:
        # an accepted reading is also answered with no data, so an expired
        # session could not be told apart afterwards.
        if not await self._activate_contract(address_id):
            _LOGGER.debug("Session expired before submission — re-authenticating")
            await self.async_close()
            await self._ensure_authenticated()
            await self._api.switch_contract(address_id)

        pod_info = self._pod_info_cache.get(uan) or await self._api.get_pod_info()
        if not pod_info:
            raise HomeAssistantError("Cannot submit: POD info not available")
        self._pod_info_cache[uan] = pod_info

        result = await self._api.submit_meter_reading(
            meter_entities, pod_info.get("installation", ""), pod_info.get("pod", "")
        )
        _LOGGER.debug("[%s] Meter reading submission result: %s", uan, result)
        if (error := _submission_error(result)) is not None:
            if "csrf" in error.lower():
                self._auth.csrf_token = ""  # log in again on the next attempt
            raise HomeAssistantError(f"Meter reading submission failed: {error}")

    async def _activate_contract(self, address_id: str) -> bool:
        """Switch to a contract; return False when the session has expired."""
        try:
            await self._api.switch_contract(address_id)
            return bool(await self._api.get_billing())
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Session check failed: %s", err)
            return False

    # ------------------------------------------------------------------
    # DataUpdateCoordinator interface
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict:
        """Fetch all data from the iHidro portal."""
        async with self._portal_lock:
            data = await self._update_data()
        self._import_index_history(data)
        return data

    @callback
    def _import_index_history(self, data: dict) -> None:
        """Feed past meter readings to long-term statistics when they changed."""
        if "recorder" not in self.hass.config.components:
            return
        # Imported here because the recorder is optional
        from .statistics import async_import_index_history

        for contract in data["contracts"]:
            uan = contract["utility_account_number"]
            readings = data.get(uan, {}).get("index_readings", [])
            for register, kind in (("1.8.0", "consumed"), ("1.8.0_P", "produced")):
                entries = _index_entries(readings, register)
                if not entries or self._imported_index.get((uan, kind)) == entries:
                    continue
                try:
                    async_import_index_history(self.hass, contract, kind, entries)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Could not import index history: %s", err)
                else:
                    self._imported_index[(uan, kind)] = entries

    async def _update_data(self) -> dict:
        try:
            await self._ensure_authenticated()
            data = await self._fetch_all()

            # Detect silent server-side session expiry: when the ASP.NET session
            # cookie expires the portal returns {"d": null} for every AJAX call
            # (HTTP 200, valid JSON, no exception).  The symptom is all contracts
            # returning empty billing dicts.  When detected, close the stale
            # session and re-authenticate before returning.
            if self._session_likely_expired(data):
                _LOGGER.debug(
                    "Hidroelectrica: silent session expiry detected — re-authenticating"
                )
                await self.async_close()
                await self._ensure_authenticated()
                data = await self._fetch_all()

            return data
        except (ConfigEntryAuthFailed, UpdateFailed):
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(
                f"Connection error: {err or type(err).__name__}"
            ) from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Unexpected Hidroelectrica update error: %s", err)
            raise UpdateFailed(f"Unexpected error: {err}") from err

    def _session_likely_expired(self, data: dict) -> bool:
        """Return True when all contracts have empty billing data.

        When the server-side ASP.NET session expires the portal returns
        ``{"d": null}`` for every AJAX endpoint (HTTP 200, no exception).
        Billing data is always present for a healthy session, so an empty
        billing dict across all contracts is a reliable expiry signal.
        """
        contracts = data.get("contracts", [])
        if not contracts:
            return False
        for contract in contracts:
            uan = contract["utility_account_number"]
            if data.get(uan, {}).get("billing"):
                return False  # at least one contract has real data
        return True  # every contract returned empty billing

    async def async_close(self) -> None:
        """Close the underlying aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
        self._auth = None
        self._api = None
        self._pod_info_cache = {}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _ensure_authenticated(self) -> None:
        """Create the session and log in if needed."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(),
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            )
            self._auth = HidroelectricaAuth(
                self._session, self._username, self._password
            )
            self._api = HidroelectricaAPI(self._session, self._auth)
            self._pod_info_cache = {}  # reset cache for new session

        if not self._auth.csrf_token:
            try:
                ok = await self._auth.async_login()
            except HidroelectricaServerError as err:
                raise UpdateFailed(
                    f"Transient iHidro server error — will retry: {err}"
                ) from err
            except (aiohttp.ClientError, TimeoutError) as err:
                raise UpdateFailed(
                    f"Connection error during login: {err or type(err).__name__}"
                ) from err
            if not ok:
                raise ConfigEntryAuthFailed(
                    "Could not log in to iHidro — check username and password"
                )

    async def _fetch_all(self) -> dict:
        """Collect data from every relevant API endpoint for all contracts."""
        assert self._api is not None  # guaranteed by _ensure_authenticated
        assert self._auth is not None

        contracts = self._auth.contracts
        if not contracts:
            # Contracts are only read at login, so force one on the next poll
            self._auth.csrf_token = ""
            raise UpdateFailed("No contracts found on the iHidro dashboard")

        result: dict = {"contracts": contracts}

        # Fetch the submission window once per refresh (not per contract — it's
        # account-level and requires the SelfMeterReading page to be loaded).
        try:
            result["meter_reading_window"] = await self._api.get_meter_reading_window()
            _LOGGER.debug(
                "Hidroelectrica: meter reading window: %s", result["meter_reading_window"]
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not fetch meter reading window: %s", err)
            result["meter_reading_window"] = {"open_date": None, "close_date": None}

        for contract in contracts:
            uan = contract["utility_account_number"]
            address_id = contract["address_id"]

            # Switch the server-side session to this contract
            try:
                await self._api.switch_contract(address_id)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not switch to contract %s (%s): %s", uan, contract["name"], err
                )
                result[uan] = {}
                continue

            result[uan] = await self._fetch_contract_data(uan)

        return result

    async def _fetch_contract_data(self, uan: str) -> dict:
        """Fetch all data for the currently active contract."""
        assert self._api is not None

        # POD / installation info — stable, cache per contract
        # (only when found, so an empty or failed answer is retried next poll)
        pod_info = self._pod_info_cache.get(uan)
        if not pod_info:
            try:
                pod_info = await self._api.get_pod_info()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("[%s] Could not fetch POD info: %s", uan, err)
            if pod_info:
                self._pod_info_cache[uan] = pod_info

        data: dict = {"uan": uan}

        # Billing
        try:
            data["billing"] = await self._api.get_billing()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[%s] Could not fetch billing data: %s", uan, err)
            data["billing"] = {}

        # Unpaid invoices
        # NOTE: the portal's BindUnpaidInvoicesdetailsinGrid endpoint does not
        # respect the active contract switch — it returns the default contract's
        # invoices regardless.  Each invoice includes a ``contractAccountID``
        # field matching its UAN, so we filter client-side to avoid showing the
        # wrong contract's debt on every device.
        try:
            invoices = await self._api.get_unpaid_invoices()
            matching = [
                inv for inv in invoices
                if str(inv.get("contractAccountID", "")) == str(uan)
            ]
            data["unpaid_invoices"] = matching[0] if matching else {}
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[%s] Could not fetch unpaid invoices: %s", uan, err)
            data["unpaid_invoices"] = {}

        # Meter readings + estimated current value
        if pod_info:
            installation = pod_info.get("installation", "")
            pod = pod_info.get("pod", "")
            try:
                readings = await self._api.get_meter_readings(installation, pod)
                data["meter"] = _parse_meter_readings(readings)
                data["meter_readings"] = readings  # raw list for number/button entities

                # Fetch the portal's estimated current value for each register
                estimates: dict[str, int | None] = {}
                for reading in readings:
                    try:
                        est = await self._api.get_estimated_meter_value(
                            reading, installation
                        )
                        estimates[reading.get("Registers", "")] = est
                    except Exception as est_err:  # noqa: BLE001
                        _LOGGER.debug(
                            "[%s] Could not fetch estimate for register %s: %s",
                            uan,
                            reading.get("Registers"),
                            est_err,
                        )
                data["meter_estimates"] = estimates
                data["meter"]["estimated_value"] = estimates.get("1.8.0")
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("[%s] Could not fetch meter data: %s", uan, err)
                data["meter"] = {}
                data["meter_readings"] = []
                data["meter_estimates"] = {}

            # Index history
            try:
                index_readings = await self._api.get_index_history(installation, pod)
                data["index_history"] = _parse_index_history(index_readings)
                data["index_readings"] = index_readings
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("[%s] Could not fetch index history: %s", uan, err)
                data["index_history"] = {}
        else:
            data["meter"] = {}
            data["meter_readings"] = []
            data["meter_estimates"] = {}
            data["index_history"] = {}

        # Usage
        try:
            usage_raw = await self._api.get_usage()
            data["usage"] = _parse_usage(usage_raw)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[%s] Could not fetch usage data: %s", uan, err)
            data["usage"] = {}

        # Invoice history
        try:
            data["invoice_history"] = await self._api.get_invoice_history()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[%s] Could not fetch invoice history: %s", uan, err)
            data["invoice_history"] = []

        return data


# ------------------------------------------------------------------
# Data-parsing helpers
# ------------------------------------------------------------------


def _index_entries(readings: list[dict], register: str) -> list[tuple[date, int]]:
    """Return the date-sorted (date, index) readings of one register."""
    entries = []
    for r in readings:
        if r.get("Registers") != register:
            continue
        day = _parse_portal_date(r.get("Date"))
        index = _safe_int(r.get("Index"))
        if day is not None and index is not None:
            entries.append((day, index))
    return sorted(entries)


def _parse_index_history(readings: list[dict]) -> dict:
    """Build a dict of {(year, month): kwh} from raw index readings.

    Each reading has a cumulative ``Index`` (kWh).  Monthly consumption is
    derived as the delta between the first and last reading within each
    calendar month (sorted by date), using only ``Registers == '1.8.0'``
    (consumed energy).
    """
    entries = _index_entries(readings, "1.8.0")
    if not entries:
        return {}

    # Group by (year, month), keep min/max index
    from collections import defaultdict
    by_month: dict[tuple[int, int], list[int]] = defaultdict(list)
    for dt, idx in entries:
        by_month[(dt.year, dt.month)].append(idx)

    # Consumption in a month = last index of month − last index of previous month
    sorted_months = sorted(by_month.keys())
    result: dict[tuple[int, int], float] = {}
    for i, ym in enumerate(sorted_months):
        if i == 0:
            # First month: delta within the month itself
            vals = by_month[ym]
            result[ym] = float(max(vals) - min(vals))
        else:
            prev_ym = sorted_months[i - 1]
            prev_last = max(by_month[prev_ym])
            curr_last = max(by_month[ym])
            result[ym] = float(max(0.0, curr_last - prev_last))

    return result


def _parse_meter_readings(readings: list[dict]) -> dict:
    """Flatten the per-register reading list into a single dict."""
    result: dict = {}
    for r in readings:
        register = r.get("Registers", "")
        if register == "1.8.0":
            result["consumed_index"] = _safe_int(r.get("PrevMRResult"))
            result["reading_date"] = r.get("prevMRDate", "")
            result["serial_number"] = r.get("SerialNumber", "")
            result["pod"] = r.get("POD", "")
            result["distributor"] = r.get("Distributor", "")
        elif register == "1.8.0_P":
            result["produced_index"] = _safe_int(r.get("PrevMRResult"))
    return result


def _parse_usage(raw: dict) -> dict:
    """Extract last-month stats and long-term averages from the usage payload."""
    result: dict = {}
    series = raw.get("objUsageGenerationResultSetTwo", [])
    if series:
        last = series[-1]
        result["last_month_cost"] = parse_number(last.get("UsageValue"))
        result["last_month_kwh"] = parse_number(last.get("value"))
        result["last_month_label"] = (
            f"{last.get('Month', '')}/{last.get('Year', '')}"
        )

    tentative = raw.get("getTentativeData", [])
    if tentative:
        t = tentative[0]
        result["monthly_avg_cost"] = parse_number(t.get("Average"))
        result["monthly_max_cost"] = parse_number(t.get("Highest"))

    return result


def _parse_portal_date(date_str: str | None) -> date | None:
    """Parse a DD/MM/YYYY date string, returning None on failure."""
    if not date_str:
        return None
    try:
        parts = date_str.strip().split("/")
        if len(parts) != 3:
            return None
        return date(int(parts[2]), int(parts[1]), int(parts[0]))
    except (ValueError, IndexError):
        return None


def _safe_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def parse_number(value: object) -> float | None:
    """Parse a portal number such as ``67,34``, ``1.234,56`` or ``67.34``.

    When both separators are present the last one is the decimal separator.
    """
    text = str(value).strip()
    if text.rfind(",") > text.rfind("."):
        text = text.replace(".", "").replace(",", ".")
    else:
        text = text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _submission_error(result: object) -> str | None:
    """Return why a submission response is a failure, or None if it is not.

    Recognises a rejected CSRF token ("Token CSRF nevalid") and the portal's
    error envelopes, which are the ones seen in the login flow.  ``None`` is the
    normal answer to an accepted reading.
    """
    if "csrf" in str(result).lower():
        return "invalid CSRF token"
    if isinstance(result, dict):
        for key, field in (("dtException", "MessageInformation"), ("dtResponse", "Message")):
            rows = result.get(key)
            row = rows[0] if isinstance(rows, list) and rows else {}
            if key == "dtException" and key in result or str(row.get("Status")) == "0":
                return row.get(field) or "the portal rejected the reading"
    return None
