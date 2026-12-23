"""End-to-end tests against the fake portal."""

import asyncio
from datetime import timedelta

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

BUTTON = "button.hidroelectrica_{}_submit_meter_reading"
NUMBER = "number.hidroelectrica_{}_meter_index_consumed_input"
UAN1, UAN2 = "8000000001", "8000000002"


async def _setup(hass, entry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _press(hass, uan) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": BUTTON.format(uan)}, blocking=True
    )


async def _stage(hass, uan, value) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": NUMBER.format(uan), "value": value}, blocking=True
    )


async def test_documented_entity_ids_and_large_balance(hass, portal, entry):
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    for uan in (UAN1, UAN2):
        assert hass.states.get(f"sensor.hidroelectrica_{uan}_balance").state == "1234.56"
        assert hass.states.get(BUTTON.format(uan))


async def test_submit_after_session_expiry_logs_in_again(hass, portal, entry):
    await _setup(hass, entry)
    await _stage(hass, UAN1, 150)
    portal.expired = True
    await _press(hass, UAN1)

    assert portal.logins == 2
    ((active, payload),) = portal.submissions
    assert active == "1"
    assert payload["pod_value"] == "P1"
    entities = payload["objSubmitMeterReadProxy"]["UsageSelfMeterReadEntity"]
    assert entities[0]["newmeterread"] == "150"
    assert entry.runtime_data.pending_meter_index[UAN1] == {}


@pytest.mark.parametrize(
    "response",
    [
        "Token CSRF nevalid",
        {"Message": "Token CSRF nevalid"},
        {"dtException": [{"MessageInformation": "boom"}]},
        {"dtResponse": [{"Status": "0", "Message": "no"}]},
    ],
)
async def test_failed_submission_raises_and_keeps_value(hass, portal, entry, response):
    await _setup(hass, entry)
    await _stage(hass, UAN1, 150)
    portal.submit_response = response
    with pytest.raises(HomeAssistantError):
        await _press(hass, UAN1)
    assert len(portal.submissions) == 1
    assert entry.runtime_data.pending_meter_index[UAN1] == {"1.8.0": 150}


async def test_empty_response_is_an_accepted_submission(hass, portal, entry):
    await _setup(hass, entry)
    await _stage(hass, UAN1, 150)
    portal.submit_response = None
    await _press(hass, UAN1)
    assert len(portal.submissions) == 1
    assert entry.runtime_data.pending_meter_index[UAN1] == {}


async def test_rejected_csrf_token_logs_in_on_next_attempt(hass, portal, entry):
    await _setup(hass, entry)
    portal.submit_response = "Token CSRF nevalid"
    with pytest.raises(HomeAssistantError):
        await _press(hass, UAN1)
    assert portal.logins == 1
    portal.submit_response = None
    await _press(hass, UAN1)
    assert portal.logins == 2


async def test_submission_during_poll_uses_right_contract(hass, portal, entry):
    await _setup(hass, entry)
    poll = asyncio.create_task(entry.runtime_data.async_refresh())
    await asyncio.sleep(0)
    await asyncio.gather(_press(hass, UAN1), _press(hass, UAN2), poll)
    got = {(active, p["pod_value"]) for active, p in portal.submissions}
    assert got == {("1", "P1"), ("2", "P2")}


async def test_http_401_on_poll_does_not_start_reauth(hass, portal, entry):
    await _setup(hass, entry)
    portal.fail["GetAllPODBind"] = aiohttp.ClientResponseError(None, (), status=401)
    entry.runtime_data._pod_info_cache.clear()
    await entry.runtime_data.async_refresh()
    assert not hass.config_entries.flow.async_progress()

    portal.fail.clear()
    await entry.runtime_data.async_refresh()
    assert hass.states.get(f"sensor.hidroelectrica_{UAN1}_meter_consumed").state == "100"


async def test_no_contracts_retries_and_closes_session(hass, portal, entry, monkeypatch):
    sessions = []
    original = aiohttp.ClientSession

    def track(*args, **kwargs):
        sessions.append(original(*args, **kwargs))
        return sessions[-1]

    monkeypatch.setattr(
        "custom_components.hidroelectrica.coordinator.aiohttp.ClientSession", track
    )
    portal.contracts = []
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert sessions and all(s.closed for s in sessions)


async def test_new_contract_and_new_year_add_entities(hass, portal, entry, freezer):
    freezer.move_to("2026-12-31 12:00:00+00:00")
    second = portal.contracts.pop()
    await _setup(hass, entry)
    assert hass.states.get(BUTTON.format(UAN2)) is None

    portal.contracts.append(second)
    portal.expired = True  # contracts are re-read at login
    freezer.tick(timedelta(days=2))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert dt_util.now().year == 2027
    assert hass.states.get(BUTTON.format(UAN2))
    assert hass.states.get(f"sensor.hidroelectrica_{UAN2}_balance")
    assert hass.states.get(f"sensor.hidroelectrica_{UAN1}_consumption_history_2027")
