"""Frank Energie electricity price analysis binary sensors."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import event
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .account import AccountCoordinator
from .const import (
    ATTRIBUTION,
    CONF_CHEAPEST_PERIOD_ONLY_WHEN_CHEAP,
    DATA_ELECTRICITY,
    DEFAULT_CHEAPEST_PERIOD_ONLY_WHEN_CHEAP,
    ICON,
    PRICE_LEVEL_CHEAP,
    PRICE_LEVEL_CHEAP_SOLAR,
    enabled_groups,
    key_enabled,
)
from .coordinator import FrankEnergieCoordinator
from .device import device_info
from .price_analysis import AnalysisResult, PriceAnalysisCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Frank Energie binary sensor entries."""
    runtime_data = config_entry.runtime_data
    price_analysis_coordinator = runtime_data.price_analysis
    account_coordinator = runtime_data.account
    groups = enabled_groups(config_entry)

    if key_enabled("tomorrow_prices_available", groups):
        async_add_entities([TomorrowPricesAvailableBinarySensor(runtime_data.coordinator, config_entry)], False)

    # price_analysis_coordinator is None when the price_analysis sensor group
    # is disabled (see __init__.py): no PriceAnalysisCoordinator is created
    # or refreshed in that case, so these entities are skipped entirely.
    #
    # update_before_add=False: these read PriceAnalysisCoordinator.data, which
    # is already populated by the time platforms are set up (see sensor.py's
    # async_setup_entry for the full rationale).
    if price_analysis_coordinator is not None:
        async_add_entities(
            [
                CheapPriceNowBinarySensor(price_analysis_coordinator, config_entry),
                CheapestPeriodNowBinarySensor(price_analysis_coordinator, config_entry),
            ],
            False,
        )

    if account_coordinator is not None:
        async_add_entities(
            [
                SmartFeedInBinarySensor(account_coordinator, config_entry),
                AppNoticeBinarySensor(account_coordinator, config_entry),
            ],
            False,
        )


class TomorrowPricesAvailableBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """On when tomorrow's electricity prices have been published.

    Backed by the main FrankEnergieCoordinator (not the price analysis
    coordinator), so it is available for both authenticated and public
    entries. "Tomorrow" matches the coordinator's own definition (see
    FrankEnergieCoordinator._next_update_interval, which uses
    `bool(data[DATA_ELECTRICITY].tomorrow)` the same way).
    """

    _attr_attribution = ATTRIBUTION
    _attr_icon = "mdi:calendar-clock"
    _attr_has_entity_name = True
    _attr_translation_key = "tomorrow_prices_available"
    coordinator: FrankEnergieCoordinator

    def __init__(self, coordinator: FrankEnergieCoordinator, entry: ConfigEntry) -> None:
        """Initialize the tomorrow prices available binary sensor."""
        self._attr_unique_id = f"{entry.unique_id}.tomorrow_prices_available"
        self._attr_device_info = device_info(entry)
        super().__init__(coordinator)

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data
        if data is None:
            return None
        return bool(data[DATA_ELECTRICITY].tomorrow)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.is_on:
            return {}
        amsterdam_tomorrow = dt_util.now(dt_util.get_time_zone("Europe/Amsterdam")).date() + timedelta(days=1)
        return {"date": amsterdam_tomorrow.isoformat()}

    async def async_added_to_hass(self) -> None:
        """Register the quarter-hourly refresh, so `is_on` flips off again right after midnight."""
        await super().async_added_to_hass()
        self.async_on_remove(
            event.async_track_utc_time_change(
                self.hass,
                self._handle_scheduled_update,
                minute=[0, 15, 30, 45],
                second=0,
            )
        )

    @callback
    def _handle_scheduled_update(self, _now) -> None:
        """Handle a scheduled update."""
        self.async_write_ha_state()


class FrankEnergiePriceAnalysisBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Base class for the price analysis binary sensors backed by PriceAnalysisCoordinator."""

    _attr_attribution = ATTRIBUTION
    _attr_icon = ICON
    _attr_has_entity_name = True
    coordinator: PriceAnalysisCoordinator

    def __init__(self, coordinator: PriceAnalysisCoordinator, key: str, entry: ConfigEntry) -> None:
        """Initialize the price analysis binary sensor."""
        self._attr_unique_id = f"{entry.unique_id}.{key}"
        self._attr_translation_key = key
        self._attr_device_info = device_info(entry)
        super().__init__(coordinator)

    @property
    def _result(self) -> AnalysisResult | None:
        """Return the cached analysis result, or None when there is no data yet."""
        return self.coordinator.data

    @property
    def available(self) -> bool:
        """Unavailable when there is no analysis result."""
        return super().available and self._result is not None


class CheapPriceNowBinarySensor(FrankEnergiePriceAnalysisBinarySensor):
    """On when the current electricity price is cheap or cheap + solar."""

    def __init__(self, coordinator: PriceAnalysisCoordinator, entry: ConfigEntry) -> None:
        """Initialize the cheap price now binary sensor."""
        super().__init__(coordinator, "cheap_price_now", entry)

    @property
    def is_on(self) -> bool | None:
        result = self._result
        if result is None:
            return None
        return result.current_level in (PRICE_LEVEL_CHEAP, PRICE_LEVEL_CHEAP_SOLAR)


class CheapestPeriodNowBinarySensor(FrankEnergiePriceAnalysisBinarySensor):
    """On while now is within today's cheapest electricity period."""

    def __init__(self, coordinator: PriceAnalysisCoordinator, entry: ConfigEntry) -> None:
        """Initialize the cheapest period now binary sensor."""
        super().__init__(coordinator, "cheapest_period_now", entry)
        self._only_when_cheap = entry.options.get(
            CONF_CHEAPEST_PERIOD_ONLY_WHEN_CHEAP, DEFAULT_CHEAPEST_PERIOD_ONLY_WHEN_CHEAP
        )

    @property
    def is_on(self) -> bool | None:
        result = self._result
        if result is None:
            return None
        cheapest_period = result.today.cheapest_period
        if cheapest_period is None:
            return False
        if self._only_when_cheap and cheapest_period.average_price > result.cheap_threshold:
            return False
        now = dt_util.utcnow()
        return cheapest_period.start <= now < cheapest_period.end


class FrankEnergieAccountBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Base class for the account binary sensors backed by AccountCoordinator."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    coordinator: AccountCoordinator
    _key: str

    def __init__(self, coordinator: AccountCoordinator, entry: ConfigEntry) -> None:
        """Initialize the account binary sensor."""
        self._attr_unique_id = f"{entry.unique_id}.{self._key}"
        self._attr_translation_key = self._key
        self._attr_device_info = device_info(entry)
        super().__init__(coordinator)

    @property
    def _record(self) -> Any:
        """Return the part of the account data this sensor reads, or None when it is unavailable."""
        raise NotImplementedError

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        # Unavailable only when the part failed and there is no kept value; None otherwise means "off".
        return super().available and data is not None and (self._key not in data.failed or self._record is not None)


class SmartFeedInBinarySensor(FrankEnergieAccountBinarySensor):
    """On when Smart feed-in ('Slim terugleveren') is activated for the account."""

    _key = "smart_feed_in"

    @property
    def _record(self):
        data = self.coordinator.data
        return data.smart_feed_in if data is not None else None

    @property
    def is_on(self) -> bool | None:
        return self._record.is_activated if self._record is not None else False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self._record
        if status is None:
            return {}
        return {
            "is_available_in_country": status.is_available_in_country,
            "has_accepted_terms": status.has_accepted_terms,
        }


class AppNoticeBinarySensor(FrankEnergieAccountBinarySensor):
    """On while Frank Energie shows an active notice in its app."""

    _key = "app_notice"

    @property
    def _record(self):
        data = self.coordinator.data
        return data.app_notice if data is not None else None

    @property
    def is_on(self) -> bool | None:
        return bool(self._record.get("active")) if self._record is not None else False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        notice = self._record
        if notice is None:
            return {}
        return {"title": notice.get("title"), "message": notice.get("message")}
