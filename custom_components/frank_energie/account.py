"""Coordinator for account data (see const.SENSOR_GROUP_ACCOUNT)."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from python_frank_energie.exceptions import AuthException, AuthRequiredException, FrankEnergieException
from python_frank_energie.models import UserSmartFeedInStatus
from python_frank_energie.weighted_average_prices import WeightedAveragePrices

from .coordinator import FrankEnergieCoordinator

LOGGER = logging.getLogger(__name__)

_PART_ERRORS = (AuthException, AuthRequiredException, FrankEnergieException, ValueError)
_PARTS = ("smart_feed_in", "weighted_prices", "app_notice", "rewards", "tree_certificates")


@dataclass(frozen=True)
class AccountData:
    """Cached account data; a part is None when it is unavailable."""

    smart_feed_in: UserSmartFeedInStatus | None
    weighted_prices: WeightedAveragePrices | None
    app_notice: dict[str, Any] | None
    rewards: dict[str, dict[str, Any] | None] | None
    tree_certificates: list[dict[str, Any]] | None
    month: str  # the "YYYY-MM" of the weighted prices
    failed: frozenset[str] = frozenset()  # parts whose fetch raised this cycle (value kept or None)


class AccountCoordinator(DataUpdateCoordinator[AccountData]):
    """Fetches the Smart feed-in status, weighted prices, app notice, rewards and tree certificates.

    Reuses the main FrankEnergieCoordinator's api client and site_reference, so token
    renewal and persistence stay with the main coordinator.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, price_coordinator: FrankEnergieCoordinator) -> None:
        """Initialize the account coordinator."""
        self.entry = entry
        self.price_coordinator = price_coordinator
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name="Frank Energie account",
            update_interval=timedelta(hours=6),
        )

    async def _async_update_data(self) -> AccountData:
        """Fetch the five parts concurrently; a failing part keeps its previous value."""
        api = self.price_coordinator.api
        month = dt_util.now(dt_util.get_time_zone("Europe/Amsterdam")).strftime("%Y-%m")
        try:
            results = await asyncio.gather(
                api.user_smart_feed_in(),
                api.weighted_average_prices(self.price_coordinator.site_reference, month),
                api.app_notice(),
                api.user_rewards_data(),
                api.tree_certificates(),
                return_exceptions=True,
            )
        finally:
            # Tokens can be renewed inside the queries, even when one failed.
            if api.is_authenticated:
                self.price_coordinator._async_persist_tokens()

        values: dict[str, Any] = {}
        failed: set[str] = set()
        for name, result in zip(_PARTS, results):
            if isinstance(result, BaseException):
                if not isinstance(result, _PART_ERRORS):
                    raise result
                LOGGER.warning("Could not update account data '%s', using previous data: %s", name, result)
                failed.add(name)
                values[name] = getattr(self.data, name) if self.data is not None else None
            else:
                values[name] = result
        if len(failed) == len(_PARTS):
            raise UpdateFailed("Could not fetch account data")
        # A kept weighted price keeps its own month label.
        if "weighted_prices" in failed and self.data is not None:
            month = self.data.month
        return AccountData(**values, month=month, failed=frozenset(failed))
