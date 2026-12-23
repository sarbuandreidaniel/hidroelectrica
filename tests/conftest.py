"""Fixtures: an in-memory iHidro portal with server-side session state."""

import asyncio

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hidroelectrica.api import HidroelectricaAPI
from custom_components.hidroelectrica.auth import HidroelectricaAuth
from custom_components.hidroelectrica.const import DOMAIN

CONTRACTS = [
    {"address_id": "1", "utility_account_number": "8000000001", "name": "A (8000000001)"},
    {"address_id": "2", "utility_account_number": "8000000002", "name": "B (8000000002)"},
]


class FakePortal:
    """Answers like the portal: an expired session yields ``None`` for every call."""

    def __init__(self) -> None:
        self.contracts = list(CONTRACTS)
        self.logins = 0
        self.expired = True
        self.active: str | None = None
        self.submissions: list[tuple[str, dict]] = []
        self.submit_response: object = {"ok": True}
        self.index_history: list[dict] = []
        self.window = {"open_date": None, "close_date": None}
        self.fail: dict[str, Exception] = {}

    async def login(self, auth) -> bool:
        self.logins += 1
        self.expired = False
        auth.csrf_token = "token"
        auth.contracts = list(self.contracts)
        return True

    async def post(self, url: str, payload: dict) -> object:
        await asyncio.sleep(0)  # let concurrent callers interleave
        page, method = url.split("/")[-2:]
        if method in self.fail:
            raise self.fail[method]
        if self.expired:
            return None
        if method == "HandleAddressDropDownChange":
            self.active = payload["ddlAddressSelectedValue"]
            return "ok"
        if method == "LoadBilling":
            return {"ToTalBalance": "1.234,56"}
        if method == "GetAllPODBind":
            return {"Data": [{"installation": f"I{self.active}", "pod": f"P{self.active}"}]}
        if page == "SelfMeterReading.aspx" and method == "LoadW2UIGridData":
            return [{"Registers": "1.8.0", "PrevMRResult": "100", "POD": payload["podvalue"]}]
        if page == "IndexHistory.aspx" and method == "LoadW2UIGridData":
            return self.index_history
        if method == "GetMeterValue":
            return 110
        if method == "SubmitSelfMeterReading":
            self.submissions.append((self.active, payload))
            return self.submit_response
        return []


@pytest.fixture(autouse=True)
def _enable_custom_integrations(recorder_mock, enable_custom_integrations):
    return


@pytest.fixture
def portal(monkeypatch) -> FakePortal:
    fake = FakePortal()

    async def window(_api):
        return fake.window

    monkeypatch.setattr(HidroelectricaAuth, "async_login", lambda auth: fake.login(auth))
    monkeypatch.setattr(HidroelectricaAPI, "_post", lambda _api, u, p: fake.post(u, p))
    monkeypatch.setattr(HidroelectricaAPI, "get_meter_reading_window", window)
    return fake


@pytest.fixture
def entry(hass) -> MockConfigEntry:
    config_entry = MockConfigEntry(
        domain=DOMAIN, data={"username": "user", "password": "pass"}
    )
    config_entry.add_to_hass(hass)
    return config_entry
