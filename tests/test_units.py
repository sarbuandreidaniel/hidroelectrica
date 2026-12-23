"""Tests for parsing, login and the config flow."""

import json
import re
from pathlib import Path

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.hidroelectrica import auth as auth_mod
from custom_components.hidroelectrica.auth import (
    HidroelectricaAuth,
    HidroelectricaServerError,
    _extract_contracts,
)
from custom_components.hidroelectrica.coordinator import parse_number

COMPONENT = Path(auth_mod.__file__).parent


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("67,34", 67.34), ("67.34", 67.34), ("1.234,56", 1234.56), ("1,234.56", 1234.56),
        ("-1.234.567,8", -1234567.8), (12, 12.0), (None, None), ("", None), ("n/a", None),
    ],
)
def test_parse_number(raw, expected):
    assert parse_number(raw) == expected


def test_contract_names_are_unescaped():
    html = "<li role='listitem' data-id=80 Addressid=7><a href='#'>Gr&#226;ul &amp; Co</a>"
    assert _extract_contracts(html)[0]["name"] == "Grâul & Co"


class _Response:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def text(self):
        return self.body

    read = text


class _Session:
    def get(self, _url):
        return _Response("<html>maintenance</html>")

    def post(self, *_args, **_kwargs):
        return _Response(json.dumps({"d": json.dumps([{"DashboardOption": 1}])}))


async def test_missing_csrf_is_not_a_credentials_failure():
    with pytest.raises(HidroelectricaServerError):
        await HidroelectricaAuth(_Session(), "u", "p").async_login()


async def test_flow_reports_portal_errors_as_cannot_connect(hass, monkeypatch):
    async def login(_auth):
        raise HidroelectricaServerError("down")

    monkeypatch.setattr(HidroelectricaAuth, "async_login", login)
    result = await hass.config_entries.flow.async_init(
        "hidroelectrica",
        context={"source": "user"},
        data={"username": "u", "password": "p"},
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reauth_flow(hass, portal, entry):
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"password": "new"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"


def test_translations_have_the_same_keys():
    def keys(node, prefix=""):
        if not isinstance(node, dict):
            return {prefix}
        return {k for name, child in node.items() for k in keys(child, f"{prefix}.{name}")}

    files = ["strings.json", "translations/en.json", "translations/ro.json"]
    first, *rest = (keys(json.loads((COMPONENT / f).read_text("utf-8"))) for f in files)
    assert all(other == first for other in rest)
    used = set(re.findall(r'"base"\] = "(\w+)"', (COMPONENT / "config_flow.py").read_text()))
    assert {f".config.error.{e}" for e in used} <= first
