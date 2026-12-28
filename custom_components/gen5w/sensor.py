"""Sensor entities for Hyundai / Kia / Genesis Gen5W."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPower,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import Gen5wVehicleCoordinator
from .entity import Gen5wBaseEntity


@dataclass(frozen=True)
class Gen5wSensorSpec:
    key: str
    name: str
    icon: str | None
    unit: str | None
    device_class: SensorDeviceClass | None
    state_class: SensorStateClass | None
    value_fn: Callable[[Gen5wVehicleCoordinator], Any]
    precision: int | None = None


SENSOR_SPECS: tuple[Gen5wSensorSpec, ...] = (
    Gen5wSensorSpec(
        "hv_soc",
        "HV Battery",
        "mdi:battery-high",
        PERCENTAGE,
        SensorDeviceClass.BATTERY,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("hv_soc"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "hv_energy_kwh",
        "HV Battery Energy",
        "mdi:lightning-bolt",
        UnitOfEnergy.KILO_WATT_HOUR,
        SensorDeviceClass.ENERGY_STORAGE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("hv_energy_kwh"),
        precision=2,
    ),
    Gen5wSensorSpec(
        "hv_soh",
        "HV Battery SOH",
        "mdi:heart-pulse",
        PERCENTAGE,
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("hv_soh"),
        precision=0,
    ),
    Gen5wSensorSpec(
        "hv_pack_temp_min_c",
        "HV Pack Min Temperature",
        "mdi:thermometer",
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("hv_pack_temp_min_c"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "dte_km",
        "Estimated Range",
        "mdi:map-marker-distance",
        UnitOfLength.KILOMETERS,
        SensorDeviceClass.DISTANCE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("dte_km"),
        precision=0,
    ),
    Gen5wSensorSpec(
        "remain_charge_min",
        "Remaining Charge Time",
        "mdi:timer-outline",
        UnitOfTime.MINUTES,
        SensorDeviceClass.DURATION,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("remain_charge_min"),
        precision=0,
    ),
    Gen5wSensorSpec(
        "ac_charge_kw",
        "AC Charging Power",
        "mdi:ev-station",
        UnitOfPower.KILO_WATT,
        SensorDeviceClass.POWER,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("ac_charge_kw"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "soc_12v",
        "12V Auxiliary Battery",
        "mdi:car-battery",
        PERCENTAGE,
        SensorDeviceClass.BATTERY,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("soc_12v"),
        precision=0,
    ),
    Gen5wSensorSpec(
        "odometer",
        "Odometer",
        "mdi:counter",
        UnitOfLength.KILOMETERS,
        SensorDeviceClass.DISTANCE,
        SensorStateClass.TOTAL_INCREASING,
        lambda c: (c.state.get("vehicle") or {}).get("odometer"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "outside_temp_c",
        "Outside Temperature",
        "mdi:sun-thermometer",
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("outside_temp_c"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "speed_kmh",
        "Speed",
        "mdi:speedometer",
        UnitOfSpeed.KILOMETERS_PER_HOUR,
        SensorDeviceClass.SPEED,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("speed_kmh", 0.0 if not c.online else None),
        precision=1,
    ),
    Gen5wSensorSpec(
        "power_mode",
        "Head Unit State",
        "mdi:power",
        None,
        None,
        None,
        lambda c: (c.state.get("vehicle") or {}).get("power_mode", "online" if c.online else "asleep"),
    ),
    Gen5wSensorSpec(
        "wifi_rssi",
        "Home Wi-Fi Signal",
        "mdi:wifi",
        SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        SensorDeviceClass.SIGNAL_STRENGTH,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("network") or {}).get("wifi_rssi") if c.online else None,
    ),
    Gen5wSensorSpec(
        "adb_endpoint",
        "Wireless ADB Endpoint",
        "mdi:console-network",
        None,
        None,
        None,
        lambda c: (c.state.get("network") or {}).get("adb_endpoint") or (f"{c.car_ip}:{c.adb_port}" if c.car_ip else "closed"),
    ),
    Gen5wSensorSpec(
        "queued_commands",
        "Queued Wake Commands",
        "mdi:tray-full",
        "jobs",
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: len(c.queued_commands),
    ),
    Gen5wSensorSpec(
        "spool_count",
        "Spooled Car Archives",
        "mdi:archive-clock",
        "archives",
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.state.get("vehicle") or {}).get("spool_count", 0),
    ),
    Gen5wSensorSpec(
        "last_trip_distance_mi",
        "Last Trip Distance",
        "mdi:road-variant",
        UnitOfLength.MILES,
        SensorDeviceClass.DISTANCE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.store.latest_drive() or {}).get("distance_mi"),
    ),
    Gen5wSensorSpec(
        "last_trip_efficiency",
        "Last Trip Efficiency",
        "mdi:leaf-circle-outline",
        "mi/kWh",
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.store.latest_drive() or {}).get("mi_per_kwh"),
        precision=2,
    ),
    Gen5wSensorSpec(
        "avg_efficiency_30d",
        "30-Day Avg Efficiency",
        "mdi:leaf-circle",
        "mi/kWh",
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: c.rollup_metrics().get("avg_efficiency_30d_mi_kwh"),
        precision=2,
    ),
    Gen5wSensorSpec(
        "distance_30d_mi",
        "30-Day Distance Driven",
        "mdi:map-marker-path",
        UnitOfLength.MILES,
        SensorDeviceClass.DISTANCE,
        SensorStateClass.MEASUREMENT,
        lambda c: c.rollup_metrics().get("distance_30d_mi"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "est_driving_cost_30d",
        "30-Day Est. Driving Cost",
        "mdi:currency-usd",
        "USD",
        SensorDeviceClass.MONETARY,
        None,
        lambda c: c.rollup_metrics().get("est_driving_cost_30d_usd"),
        precision=2,
    ),
    Gen5wSensorSpec(
        "min_12v_7d",
        "7-Day 12V Aux Minimum",
        "mdi:car-battery",
        PERCENTAGE,
        SensorDeviceClass.BATTERY,
        SensorStateClass.MEASUREMENT,
        lambda c: c.rollup_metrics().get("min_12v_7d_pct"),
        precision=0,
    ),
    Gen5wSensorSpec(
        "battery_12v_health",
        "12V Battery Health",
        "mdi:car-battery",
        None,
        None,
        None,
        lambda c: c.battery_12v_summary().get("verdict"),
    ),
    Gen5wSensorSpec(
        "battery_12v_parked_drain",
        "12V Parked Drain Rate",
        "mdi:battery-arrow-down-outline",
        "%/day",
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.battery_12v_summary().get("ibs") or {}).get("parked_drain_7d_pct_day"),
        precision=1,
    ),
    Gen5wSensorSpec(
        "battery_12v_topups_7d",
        "12V Parked Top-Ups (7d)",
        "mdi:battery-charging-high",
        "top-ups",
        None,
        SensorStateClass.MEASUREMENT,
        lambda c: (
            (c.battery_12v_summary().get("bvm02") or {}).get("topups_7d")
            if c.battery_12v_summary().get("bvm02_available")
            else None
        ),
        precision=0,
    ),
    Gen5wSensorSpec(
        "bvm02_voltage",
        "12V Terminal Voltage (BLE)",
        "mdi:flash-triangle",
        UnitOfElectricPotential.VOLT,
        SensorDeviceClass.VOLTAGE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.battery_12v_summary().get("bvm02") or {}).get("live_voltage_v"),
        precision=2,
    ),
    Gen5wSensorSpec(
        "bvm02_temp_c",
        "12V Sensor Temperature (BLE)",
        "mdi:thermometer",
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.battery_12v_summary().get("bvm02") or {}).get("live_temp_c"),
        precision=0,
    ),
    Gen5wSensorSpec(
        "bvm02_resting_ocv",
        "12V Resting OCV (BLE 7d)",
        "mdi:car-battery",
        UnitOfElectricPotential.VOLT,
        SensorDeviceClass.VOLTAGE,
        SensorStateClass.MEASUREMENT,
        lambda c: (c.battery_12v_summary().get("bvm02") or {}).get("resting_ocv_7d_v"),
        precision=2,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: Gen5wVehicleCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([Gen5wSensorEntity(coord, spec) for spec in SENSOR_SPECS])


class Gen5wSensorEntity(Gen5wBaseEntity, SensorEntity):
    """Push-updated Gen5W telemetry sensor."""

    def __init__(self, coordinator: Gen5wVehicleCoordinator, spec: Gen5wSensorSpec) -> None:
        super().__init__(coordinator, spec.key, spec.name)
        self._spec = spec
        self._attr_icon = spec.icon
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_device_class = spec.device_class
        self._attr_state_class = spec.state_class
        if spec.precision is not None:
            self._attr_suggested_display_precision = spec.precision

    @property
    def native_value(self) -> Any:
        return self._spec.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._key == "hv_energy_kwh":
            cap = (self.coordinator.state.get("vehicle") or {}).get("hv_capacity_kwh")
            return {"hv_capacity_kwh": cap} if isinstance(cap, (int, float)) else None
        if self._key == "power_mode":
            mods = ((self.coordinator.state.get("installed_mods") or {}).get("mods") or {})
            return {
                "online_on_home_wifi": self.coordinator.online,
                "installed_mods": {k: v.get("version") for k, v in mods.items() if isinstance(v, dict)},
            }
        if self._key == "queued_commands":
            return {"pending": [c.get("command") for c in self.coordinator.queued_commands]}
        if self._key == "est_driving_cost_30d":
            rm = self.coordinator.rollup_metrics()
            return {
                "cost_per_mile_cents": rm.get("est_cost_per_mile_cents"),
                "effective_rate_cents": rm.get("effective_rate_cents"),
                "delivery_cents": rm.get("delivery_cents"),
                "energy_used_30d_kwh": rm.get("energy_used_30d_kwh"),
                "trip_count_30d": rm.get("trip_count_30d"),
            }
        if self._key == "avg_efficiency_30d":
            rm = self.coordinator.rollup_metrics()
            return {
                "trip_count_30d": rm.get("trip_count_30d"),
                "distance_30d_mi": rm.get("distance_30d_mi"),
                "energy_used_30d_kwh": rm.get("energy_used_30d_kwh"),
            }
        if self._key == "battery_12v_health":
            b12 = self.coordinator.battery_12v_summary()
            ibs = b12.get("ibs") or {}
            bvm = b12.get("bvm02") or {}
            attrs: dict[str, Any] = {
                "reasons": b12.get("reasons") or [],
                "provisional": bool(b12.get("provisional")),
                "ibs_fault": bool(b12.get("ibs_fault")),
                "span_days": ibs.get("span_days"),
                "drive_count": ibs.get("drive_count"),
                "acceptance_7d_pts_10m": ibs.get("acceptance_7d_pts_10m"),
                "acceptance_baseline_pts_10m": ibs.get("acceptance_baseline_pts_10m"),
                "ceiling_7d_pct": ibs.get("ceiling_7d_pct"),
                "ceiling_baseline_pct": ibs.get("ceiling_baseline_pct"),
                "parked_drain_7d_pct_day": ibs.get("parked_drain_7d_pct_day"),
                "parked_drain_baseline_pct_day": ibs.get("parked_drain_baseline_pct_day"),
                "non_recovery_drives_7d": ibs.get("non_recovery_drives_7d"),
                "collapses_30d": ibs.get("collapses_30d"),
                "bvm02_available": bool(b12.get("bvm02_available")),
                "attribution": b12.get("attribution"),
            }
            if b12.get("bvm02_available"):
                attrs.update(
                    {
                        "bvm02_voltage_v": bvm.get("live_voltage_v"),
                        "resting_ocv_7d_v": bvm.get("resting_ocv_7d_v"),
                        "resting_ocv_min_7d_v": bvm.get("resting_ocv_min_7d_v"),
                        "topups_24h": bvm.get("topups_24h"),
                        "topups_7d": bvm.get("topups_7d"),
                        "topups_per_day_7d": bvm.get("topups_per_day_7d"),
                        "ibs_vs_ocv_drift_pts": bvm.get("ibs_vs_ocv_drift_pts"),
                        "drive_charge_v_median": bvm.get("drive_charge_v_median"),
                    }
                )
            return attrs
        if self._key == "bvm02_voltage":
            bvm = (self.coordinator.battery_12v_summary().get("bvm02") or {})
            if not bvm.get("available"):
                return None
            return {
                "status": bvm.get("live_status"),
                "mac": bvm.get("mac"),
                "protocol": bvm.get("protocol"),
                "protocol_label": bvm.get("protocol_label"),
                "fw_version": bvm.get("fw_version"),
                "synced_at_ms": bvm.get("synced_at_ms"),
                "sample_count": bvm.get("sample_count"),
                "resting_ocv_7d_v": bvm.get("resting_ocv_7d_v"),
                "topups_24h": bvm.get("topups_24h"),
            }
        return None
