"""Tests for AccountCoordinator and the account entities (see account.py)."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_TOKEN
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry
from python_frank_energie.exceptions import FrankEnergieException
from python_frank_energie.models import UserSmartFeedInStatus
from python_frank_energie.weighted_average_prices import WeightedAveragePriceCategory, WeightedAveragePrices

from custom_components.frank_energie import const
from custom_components.frank_energie.account import AccountCoordinator
from tests.utils import FAKE_ACCESS_TOKEN, FAKE_REFRESH_TOKEN, build_market_prices, make_me


@pytest.fixture(autouse=True)
def _freeze_midday(freezer):
    freezer.move_to("2026-01-15 12:00:00+00:00")


def make_status(activated: bool = True) -> UserSmartFeedInStatus:
    return UserSmartFeedInStatus(
        has_accepted_terms=True,
        is_activated=activated,
        is_app_onboarding_available=False,
        is_available_in_country=True,
        user_created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        user_id="user-1",
    )


def make_prices() -> WeightedAveragePrices:
    def category(price, plus):
        return WeightedAveragePriceCategory(price, plus, "kWh", [])
    return WeightedAveragePrices("id", gas=None, electricity=category(0.1, 0.12), feed_in=category(0.08, 0.09))


REWARDS = {
    "me": {},
    "userRewardsData": {"activeFriendsCount": 3, "upcomingRewards": [{}], "acceptedRewards": [{}, {}]},
}
NOTICE = {"active": True, "title": "Storing", "message": "Hallo"}
TREES = [{"treesAmount": 2}, {"treesAmount": 3}]


def install_account_data(api, status=None, prices=None, notice=NOTICE, rewards=REWARDS, trees=TREES):
    api.user_smart_feed_in.return_value = status if status is not None else make_status()
    api.weighted_average_prices.return_value = prices if prices is not None else make_prices()
    api.app_notice.return_value = notice
    api.user_rewards_data.return_value = rewards
    api.tree_certificates.return_value = trees


@pytest.fixture
def coordinator(hass, mock_api):
    entry = MockConfigEntry(domain=const.DOMAIN, data={"site_reference": "site-1"}, unique_id="frank_energie")
    entry.add_to_hass(hass)
    price_coordinator = MagicMock()
    price_coordinator.api = mock_api
    price_coordinator.site_reference = "site-1"
    return AccountCoordinator(hass, entry, price_coordinator)


async def test_fetches_all_parts_for_the_amsterdam_month(coordinator, mock_api):
    install_account_data(mock_api)
    data = await coordinator._async_update_data()

    mock_api.weighted_average_prices.assert_awaited_once_with("site-1", "2026-01")
    assert data.smart_feed_in.is_activated is True
    assert data.weighted_prices.electricity.average_market_price == 0.1
    assert (data.app_notice, data.rewards, data.tree_certificates, data.month) == (NOTICE, REWARDS, TREES, "2026-01")


@pytest.mark.parametrize("failure", [FrankEnergieException("boom"), ValueError("bad")], ids=["library", "value"])
async def test_failing_part_keeps_previous_value(coordinator, mock_api, failure):
    install_account_data(mock_api)
    coordinator.data = await coordinator._async_update_data()
    mock_api.app_notice.side_effect = failure
    mock_api.tree_certificates.return_value = [{"treesAmount": 9}]

    data = await coordinator._async_update_data()

    assert data.app_notice == NOTICE
    assert data.tree_certificates == [{"treesAmount": 9}]
    assert data.failed == {"app_notice"}


async def test_failed_weighted_prices_keep_their_month(coordinator, mock_api, freezer):
    install_account_data(mock_api)
    coordinator.data = await coordinator._async_update_data()
    freezer.move_to("2026-02-01 12:00:00+00:00")
    mock_api.weighted_average_prices.side_effect = FrankEnergieException("boom")

    assert (await coordinator._async_update_data()).month == "2026-01"


async def test_all_parts_failing_raises_update_failed(coordinator, mock_api):
    for method in ("user_smart_feed_in", "weighted_average_prices", "app_notice", "user_rewards_data",
                   "tree_certificates"):
        getattr(mock_api, method).side_effect = FrankEnergieException("boom")

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


# --------------------------------------------------------------------------
# Entities
# --------------------------------------------------------------------------


async def setup_entry(hass, api, options=None, groups=(const.SENSOR_GROUP_ACCOUNT, const.SENSOR_GROUP_FEED_IN_PRICE)):
    entry = MockConfigEntry(
        domain=const.DOMAIN,
        data={"site_reference": "site-1", CONF_ACCESS_TOKEN: FAKE_ACCESS_TOKEN, CONF_TOKEN: FAKE_REFRESH_TOKEN},
        options={const.CONF_SENSOR_GROUPS: list(groups), **(options or {})},
        unique_id="frank_energie",
    )
    entry.add_to_hass(hass)
    api.is_authenticated = True
    api.user_country.return_value = make_me("NL")
    api.user_prices.return_value = build_market_prices(datetime.now(timezone.utc), [0.2] * 4, [1.0] * 4)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def get_state(hass, entry, platform, key):
    entity_id = er.async_get(hass).async_get_entity_id(platform, const.DOMAIN, f"{entry.unique_id}.{key}")
    return hass.states.get(entity_id)


@pytest.mark.parametrize(
    ("platform", "key", "state", "attributes"),
    [
        ("sensor", "weighted_average_electricity_price", "0.1",
         {"average_market_price_plus": 0.12, "month": "2026-01"}),
        ("sensor", "weighted_average_feed_in_price", "0.08", {"average_market_price_plus": 0.09}),
        ("sensor", "trees_planted", "5", {"certificates": 2, "unit_of_measurement": "trees"}),
        ("sensor", "referred_friends", "3", {"upcoming_rewards": 1, "accepted_rewards": 2}),
        ("binary_sensor", "smart_feed_in", "on", {"is_available_in_country": True, "has_accepted_terms": True}),
        ("binary_sensor", "app_notice", "on", {"title": "Storing", "message": "Hallo"}),
        ("sensor", "weighted_average_gas_price", "unavailable", {}),  # category is None
    ],
)
async def test_account_entities(hass, enable_custom_integrations, mock_frank_energie_class, platform, key, state,
                                attributes):
    install_account_data(mock_frank_energie_class)
    entry = await setup_entry(hass, mock_frank_energie_class)

    result = get_state(hass, entry, platform, key)
    assert result.state == state
    assert {k: result.attributes.get(k) for k in attributes} == attributes


@pytest.mark.parametrize(
    ("failure", "expected"), [(None, "off"), (FrankEnergieException("boom"), "unavailable")],
    ids=["empty_is_off", "failed_without_value_is_unavailable"],
)
async def test_empty_binary_parts_are_off_and_failed_ones_unavailable(
    hass, enable_custom_integrations, mock_frank_energie_class, failure, expected
):
    install_account_data(
        mock_frank_energie_class, notice=None, rewards={"me": None, "userRewardsData": None}, trees=None
    )
    mock_frank_energie_class.user_smart_feed_in.return_value = None
    if failure is not None:
        mock_frank_energie_class.app_notice.side_effect = failure
        mock_frank_energie_class.user_smart_feed_in.side_effect = failure
    entry = await setup_entry(hass, mock_frank_energie_class)

    for key in ("app_notice", "smart_feed_in"):
        assert get_state(hass, entry, "binary_sensor", key).state == expected
    for key in ("referred_friends", "trees_planted"):
        assert get_state(hass, entry, "sensor", key).state == "unavailable"


@pytest.mark.parametrize(
    ("option", "status", "expected", "source"),
    [
        (False, True, 0.15 * 1.15 - 0.01271, "account"),
        (True, False, 0.15 - 0.01271, "account"),
        (True, None, 0.15 * 1.15 - 0.01271, "option"),
        (False, None, 0.15 - 0.01271, "option"),
    ],
    ids=["account_on", "account_off", "option_on", "option_off"],
)
async def test_feed_in_price_uses_detected_status(
    hass, enable_custom_integrations, mock_frank_energie_class, option, status, expected, source
):
    install_account_data(mock_frank_energie_class)
    mock_frank_energie_class.user_smart_feed_in.return_value = None if status is None else make_status(status)
    entry = await setup_entry(hass, mock_frank_energie_class, options={const.CONF_SMART_FEED_IN: option})

    state = get_state(hass, entry, "sensor", "elec_feed_in")
    assert state.attributes["smart_feed_in_source"] == source
    assert float(state.state) == pytest.approx(expected, abs=1e-4)
