"""Coordinator for Zendure integration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import traceback
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from math import sqrt
from pathlib import Path
from typing import Any

from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.providers import homeassistant as auth_ha
from homeassistant.components import bluetooth, persistent_notification
from homeassistant.components.number import NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api import Api
from .balance import (
    LoadTracker,
    Pack,
    Priority,
    PriorityHold,
    Stage,
    StageFilter,
    charge_choice,
    classify,
    discharge_choice,
    fill_level,
    forecast_slots,
    full_charge_due,
    lead_for,
    zendure_fill,
)
from .binary_sensor import ZendureBinarySensor
from .const import (
    CONF_AUTO_MQTT_USER,
    CONF_P1METER,
    CONF_PV_BATTERY,
    CONF_PV_CAPACITY,
    CONF_PV_DCPOWER,
    CONF_PV_FORECAST,
    CONF_PV_LOAD,
    CONF_PV_METER,
    CONF_PV_MAX_SOC,
    CONF_PV_MIN_SOC,
    CONF_PV_POWER,
    CONF_PV_SOC,
    DOMAIN,
    DeviceState,
    ManagerMode,
    ManagerState,
    SmartMode,
)
from .device import DeviceSettings, ZendureDevice, ZendureLegacy
from .entity import EntityDevice
from .fusegroup import FuseGroup
from .number import ZendureRestoreNumber
from .select import ZendureRestoreSelect, ZendureSelect
from .sensor import ZendureRestoreSensor, ZendureSensor
from .switch import ZendureSwitch

SCAN_INTERVAL = timedelta(seconds=60)

_LOGGER = logging.getLogger(__name__)

type ZendureConfigEntry = ConfigEntry[ZendureManager]


def _number_option(data: dict[str, Any], key: str, default: float) -> float:
    """Read a number from the config data; empty or invalid values give the default."""
    try:
        value = float(data.get(key))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


class ZendureManager(DataUpdateCoordinator[None], EntityDevice):
    """Class to regular update devices."""

    devices: list[ZendureDevice] = []
    fuseGroups: list[FuseGroup] = []
    simulation: bool = False

    def __init__(self, hass: HomeAssistant, entry: ZendureConfigEntry) -> None:
        """Initialize Zendure Manager."""
        super().__init__(hass, _LOGGER, name="Zendure Manager", update_interval=SCAN_INTERVAL, config_entry=entry)
        EntityDevice.__init__(self, hass, "Zendure Manager", "Zendure Manager")
        self.api = Api()
        self.operation: ManagerMode = ManagerMode.OFF
        self.operation_resume: ManagerMode = ManagerMode.MATCHING  # mode restored when the automation switch is turned on again
        self.zero_next = datetime.min
        self.zero_fast = datetime.min
        self.check_reset = datetime.min
        self.p1meterEvent: Callable[[], None] | None = None
        self.p1_history: deque[int] = deque([25, -25], maxlen=8)
        self.p1_factor = 1
        self.p1_last = 0
        self.update_count = 0

        # Solar surplus mode: read the primary PV system to charge without grid feed-in
        self.pvEvents: list[Callable[[], None]] = []
        self.pv_entities: dict[str, str] = {}
        self.pv_sensors: dict[str, ZendureSensor] = {}
        self.pv_dcpower: float | None = None
        self.pv_load: float | None = None
        self.pv_meter: float | None = None
        self.pv_battery: float | None = None
        self.pv_soc: float | None = None
        self.pv_max_soc: float | None = None
        self.surplus_charge = 0
        self.surplus_next = datetime.min
        self.surplus_next_down = datetime.min
        self.surplus_last_charge = datetime.min
        self.surplus_seen_input = 0
        self.surplus_dirty = False

        # Battery balance: which battery system (primary battery or Zendure devices) charges and discharges first
        self.pv_forecast_entity: str | None = None
        self.primary_capacity: float = SmartMode.PRIMARY_CAPACITY
        self.primary_power: float = SmartMode.PRIMARY_POWER
        self.primary_min_soc: float = SmartMode.PRIMARY_MIN_SOC
        self.charge_hold = PriorityHold(Priority.PRIMARY, SmartMode.BALANCE_HOLD)
        self.discharge_hold = PriorityHold(Priority.ZENDURE, SmartMode.BALANCE_HOLD)
        self.stage_filter = StageFilter()
        self.load_tracker = LoadTracker(SmartMode.LOAD_WINDOW)
        self.forecast_next: datetime | None = None

        self.charge: list[ZendureDevice] = []
        self.charge_limit = 0
        self.charge_optimal = 0
        self.charge_time = datetime.max
        self.charge_last = datetime.min
        self.charge_weight = 0

        self.discharge: list[ZendureDevice] = []
        self.discharge_bypass = 0
        self.discharge_produced = 0
        self.discharge_limit = 0
        self.discharge_optimal = 0
        self.discharge_weight = 0

        self.idle: list[ZendureDevice] = []
        self.idle_lvlmax = 0
        self.idle_lvlmin = 0
        self.produced = 0
        self.pwr_low = 0

    async def loadDevices(self) -> None:
        if self.config_entry is None or (data := await Api.Connect(self.hass, dict(self.config_entry.data), True)) is None:
            return
        if (mqtt := data.get("mqtt")) is None:
            return

        # get version number from integration
        integration = await async_get_integration(self.hass, DOMAIN)
        if integration is None:
            _LOGGER.error("Integration not found for domain: %s", DOMAIN)
            return
        self.attr_device_info["sw_version"] = integration.manifest.get("version", "unknown")

        self.operationstate = ZendureSensor(self, "operation_state")
        self.manualpower = ZendureRestoreNumber(self, "manual_power", None, None, "W", "power", 12000, -12000, NumberMode.BOX, True)
        # feed-in reserve for the solar surplus mode while the primary battery is not full; seed a default on first start
        self.surplus_offset = ZendureRestoreNumber(self, "surplus_offset", None, None, "W", "power", 2000, 0, NumberMode.BOX, True)
        self.surplus_offset._attr_native_value = 50  # noqa: SLF001
        # probing step for the solar surplus mode (0 = disabled); seed a sensible default on first start
        self.surplus_probe = ZendureRestoreNumber(self, "surplus_probe", None, None, "W", "power", 2000, 0, NumberMode.BOX, True)
        self.surplus_probe._attr_native_value = 100  # noqa: SLF001
        # fill level lead (%) of the primary battery in a mixed or unknown forecast; seed a default on first start
        self.primaryLead = ZendureRestoreNumber(self, "primary_lead", None, None, "%", None, 100, 0, NumberMode.BOX, True)
        self.primaryLead._attr_native_value = SmartMode.PRIMARY_LEAD  # noqa: SLF001

        # Automation status + master switch (charge/discharge control on/off)
        self.automationActive = ZendureBinarySensor(self, "automation_active", None, "running")
        self.automationSwitch = ZendureSwitch(self, "automation", self.update_automation, None, "switch", True)

        # Solar surplus diagnostics
        self.surplusTarget = ZendureSensor(self, "surplus_target", None, "W", "power", "measurement", 0)
        self.surplusMargin = ZendureSensor(self, "surplus_margin", None, "W", "power", "measurement", 0)
        self.surplusEffOffset = ZendureSensor(self, "surplus_eff_offset", None, "W", "power", "measurement", 0)
        self.surplusPrimaryFull = ZendureBinarySensor(self, "surplus_primary_full", None, None)

        # Battery balance diagnostics
        self.forecastStage = ZendureSensor(self, "forecast_stage")
        self.forecastSurplus = ZendureSensor(self, "forecast_surplus", None, "kWh", "energy", None, 1)
        self.forecastPeak = ZendureSensor(self, "forecast_peak", None, "W", "power", "measurement", 0)
        self.primaryLeadActive = ZendureSensor(self, "primary_lead_active", None, "%", None, "measurement", 0)
        self.primaryFill = ZendureSensor(self, "primary_fill", None, "%", None, "measurement", 0)
        self.zendureFill = ZendureSensor(self, "zendure_fill", None, "%", None, "measurement", 0)
        self.chargePriority = ZendureSensor(self, "charge_priority")
        self.dischargePriority = ZendureSensor(self, "discharge_priority")
        self.lastFullCharge = ZendureRestoreSensor(self, "primary_last_full_charge", None, None, "timestamp")

        self.availableKwh = ZendureSensor(self, "available_kwh", None, "kWh", "energy_storage", None, 1)
        self.totalKwh = ZendureSensor(self, "total_kwh", None, "kWh", "energy_storage", "measurement", 2)
        self.power = ZendureSensor(self, "power", None, "W", "power", "measurement", 0)
        self.globalSoc = ZendureSensor(self, "global_soc", None, "%", "battery", "measurement", 1)

        # The operation select is created last: its restore callback (update_operation) touches the
        # automation/diagnostic entities above, so they must already exist when it fires on startup.
        self.operationmode = ZendureRestoreSelect(
            self,
            "Operation",
            {0: "off", 1: "manual", 2: "smart", 3: "smart_discharging", 4: "smart_charging", 5: "store_solar", 6: "solar_surplus"},
            self.update_operation,
        )

        # load devices
        for dev in data["deviceList"]:
            try:
                if (deviceId := dev["deviceKey"]) is None or (prodModel := dev["productModel"]) is None:
                    continue
                _LOGGER.info("Adding device: %s %s => %s", deviceId, prodModel, dev)

                init = Api.createdevice.get(prodModel.lower().replace(" ", ""), None)
                if init is None:
                    _LOGGER.info("Device %s is not supported!", prodModel)
                    continue

                # create the device and mqtt server
                device = init(self.hass, deviceId, dev.get("deviceName", prodModel), dev)
                device.discharge_start = device.discharge_limit // 10
                device.discharge_optimal = device.discharge_limit // 4
                Api.devices[deviceId] = device

                # Check if we should automatically manage MQTT users (opt-in)
                auto_mqtt = self.config_entry.data.get(CONF_AUTO_MQTT_USER, False)
                if auto_mqtt and Api.localServer is not None and Api.localServer != "":
                    try:
                        psw = hashlib.md5(deviceId.encode()).hexdigest().upper()[8:24]  # noqa: S324
                        provider: auth_ha.HassAuthProvider = auth_ha.async_get_provider(self.hass)
                        credentials = await provider.async_get_or_create_credentials({"username": deviceId.lower()})
                        user = await self.hass.auth.async_get_user_by_credentials(credentials)
                        if user is None:
                            # Enforce local_only=True for technical MQTT accounts
                            user = await self.hass.auth.async_create_user(deviceId, group_ids=[GROUP_ID_USER], local_only=True)
                            await provider.async_add_auth(deviceId.lower(), psw)
                            await self.hass.auth.async_link_user(user, credentials)
                        else:
                            await provider.async_change_password(deviceId.lower(), psw)

                        _LOGGER.info("Managed MQTT user for device: %s", deviceId)

                    except Exception as err:
                        _LOGGER.error("Failed to manage MQTT user for %s: %s", deviceId, err)
                elif auto_mqtt:
                    _LOGGER.debug("Skipping auto MQTT user creation for %s: Local server not configured.", deviceId)

            except Exception as e:
                _LOGGER.error("Unable to create device %s!", e)
                _LOGGER.error(traceback.format_exc())

        self.devices = list(Api.devices.values())
        _LOGGER.info("Loaded %s devices", len(self.devices))

        # initialize the api & p1 meter
        self.api.Init(self.config_entry.data, mqtt)
        await self.update_fusegroups()
        self.update_p1meter(self.config_entry.data.get(CONF_P1METER, "sensor.power_actual"))
        self.update_pv_sensors(self.config_entry.data)
        await asyncio.sleep(1)  # allow other tasks to run

    async def update_fusegroups(self) -> None:
        _LOGGER.info("Update fusegroups")

        # updateFuseGroup callback
        async def updateFuseGroup(_entity: ZendureRestoreSelect, _value: Any) -> None:
            await self.update_fusegroups()

        fuseGroups: dict[str, FuseGroup] = {}
        for device in self.devices:
            try:
                if device.fuseGroup.onchanged is None:
                    device.fuseGroup.onchanged = updateFuseGroup

                fg: FuseGroup | None = None
                match device.fuseGroup.state:
                    case "owncircuit" | "group3600":
                        fg = FuseGroup(device.name, 3600, -3600)
                    case "group800":
                        fg = FuseGroup(device.name, 800, -1200)
                    case "group800_2400":
                        fg = FuseGroup(device.name, 800, -2400)
                    case "group1200":
                        fg = FuseGroup(device.name, 1200, -1200)
                    case "group2000":
                        fg = FuseGroup(device.name, 2000, -2000)
                    case "group2400":
                        fg = FuseGroup(device.name, 2400, -2400)
                    case "group4000":
                        fg = FuseGroup(device.name, 4000, -4000)
                    case "group5000":
                        fg = FuseGroup(device.name, 5000, -5000)
                    case "unused":
                        # only switch off, if Manager is used
                        if self.operation != ManagerMode.OFF:
                            await device.power_off()
                        continue
                    case _:
                        _LOGGER.debug("Device %s has unsupported fuseGroup state: %s", device.name, device.fuseGroup.state)
                        continue

                if fg is not None:
                    fg.devices.append(device)
                    fuseGroups[device.deviceId] = fg
            except AttributeError as err:
                _LOGGER.error("Device %s missing fuseGroup attribute: %s", device.name, err)
            except Exception as err:
                _LOGGER.error("Unable to create fusegroup for device %s (%s): %s", device.name, device.deviceId, err, exc_info=True)

        # Update the fusegroups and select options for each device
        for device in self.devices:
            try:
                fusegroups: dict[Any, str] = {
                    0: "unused",
                    1: "owncircuit",
                    2: "group800",
                    3: "group800_2400",
                    4: "group1200",
                    5: "group2000",
                    6: "group2400",
                    7: "group3600",
                    8: "group4000",
                    9: "group5000",
                }
                for deviceId, fg in fuseGroups.items():
                    if deviceId != device.deviceId:
                        fusegroups[deviceId] = f"Part of {fg.name} fusegroup"
                device.fuseGroup.setDict(fusegroups)
            except AttributeError as err:
                _LOGGER.error("Device %s missing fuseGroup attribute: %s", device.name, err)
            except Exception as err:
                _LOGGER.error("Unable to update fusegroup options for device %s (%s): %s", device.name, device.deviceId, err, exc_info=True)

        # Add devices to fusegroups
        for device in self.devices:
            if fg := fuseGroups.get(device.fuseGroup.value):
                device.fuseGrp = fg
                fg.devices.append(device)
            device.setStatus()

        # check if we can split fuse groups
        self.fuseGroups.clear()
        for fg in fuseGroups.values():
            if len(fg.devices) > 1 and fg.maxpower >= sum(d.discharge_limit for d in fg.devices) and fg.minpower <= sum(d.charge_limit for d in fg.devices):
                for d in fg.devices:
                    self.fuseGroups.append(FuseGroup(d.name, d.discharge_limit, d.charge_limit, [d]))
            else:
                for d in fg.devices:
                    d.fuseGrp = fg
                self.fuseGroups.append(fg)

    async def update_automation(self, _entity: ZendureSwitch, value: Any) -> None:
        """Master switch: enable/disable the charge/discharge automation."""
        if value:
            # turn on -> restore the last active operation mode
            target = self.operation_resume if self.operation_resume != ManagerMode.OFF else ManagerMode.MATCHING
        else:
            # turn off -> remember the current mode and hand control back to the device / Zendure app
            if self.operation != ManagerMode.OFF:
                self.operation_resume = self.operation
            target = ManagerMode.OFF

        self.operationmode.update_value(target.value)
        await self.update_operation(self.operationmode, target.value)

    async def update_operation(self, entity: ZendureSelect, _operation: Any) -> None:
        # guard against an invalid/restored option value (entity.value is None) -> keep automation off
        operation = ManagerMode(entity.value) if entity.value is not None else ManagerMode.OFF
        _LOGGER.info("Update operation: %s from: %s", operation, self.operation)

        self.operation = operation

        # reset the solar surplus probing state on every mode change
        self.surplus_charge = 0
        self.surplus_next = datetime.min
        self.surplus_next_down = datetime.min
        self.surplus_last_charge = datetime.min
        self.surplus_seen_input = 0
        self.surplus_dirty = operation == ManagerMode.SOLAR_SURPLUS

        # reflect the automation status on the status sensor and master switch
        active = operation != ManagerMode.OFF
        # remember the last active mode (from the select or the switch) so the master switch restores it
        if active:
            self.operation_resume = operation
        # these entities are created in loadDevices; guard in case the callback fires before they exist
        if getattr(self, "automationActive", None) is not None:
            self.automationActive.update_value(active)
            self.automationSwitch.update_value(active)
            self.surplusTarget.update_value(0)

        if self.p1meterEvent is not None:
            if operation != ManagerMode.OFF and (len(self.devices) == 0 or all(not d.online for d in self.devices)):
                _LOGGER.warning("No devices online, not possible to start the operation")
                persistent_notification.async_create(self.hass, "No devices online, not possible to start the operation", "Zendure", "zendure_ha")
                return

            match self.operation:
                case ManagerMode.OFF:
                    if len(self.devices) > 0:
                        for d in self.devices:
                            await d.power_off()

    async def _async_update_data(self) -> None:

        def isBleDevice(device: ZendureDevice, si: bluetooth.BluetoothServiceInfoBleak) -> bool:
            for d in si.manufacturer_data.values():
                try:
                    if d is None or len(d) <= 1:
                        continue
                    sn = d.decode("utf8")[:-1]
                    if device.snNumber.endswith(sn):
                        _LOGGER.info("Found Zendure Bluetooth device: %s", si)
                        device.attr_device_info["connections"] = {("bluetooth", str(si.address))}
                        return True
                except Exception:  # noqa: S112
                    continue
            return False

        time = datetime.now()
        kwh = 0
        for device in self.devices:
            kwh += device.kWh
            if isinstance(device, ZendureLegacy) and device.bleMac is None:
                for si in bluetooth.async_discovered_service_info(self.hass, False):
                    if isBleDevice(device, si):
                        break

            _LOGGER.debug("Update device: %s (%s)", device.name, device.deviceId)
            await device.dataRefresh(self.update_count)
            if device.hemsState.is_on and (time - device.hemsStateUpdated).total_seconds() > SmartMode.HEMSOFF_TIMEOUT:
                device.hemsState.update_value(0)
            device.setStatus()
        self.update_count += 1
        self.totalKwh.update_value(kwh)
        try:
            self.update_balance(dt_util.now())
        except Exception as err:
            _LOGGER.error("Unable to update the battery balance: %s", err)
            _LOGGER.error(traceback.format_exc())

        # Manually update the timer
        if self.hass and self.hass.loop.is_running():
            self._schedule_refresh()

    def update_p1meter(self, p1meter: str | None) -> None:
        """Update the P1 meter sensor."""
        _LOGGER.debug("Updating P1 meter to: %s", p1meter)
        if self.p1meterEvent:
            self.p1meterEvent()
        if p1meter:
            self.p1meterEvent = async_track_state_change_event(self.hass, [p1meter], self._p1_changed)
            if (entity := self.hass.states.get(p1meter)) is not None and entity.attributes.get("unit_of_measurement", "W") in ("kW", "kilowatt", "kilowatts"):
                self.p1_factor = 1000
        else:
            self.p1meterEvent = None

    def update_pv_sensors(self, data: dict[str, Any]) -> None:
        """Track the primary PV system sensors used by the solar surplus mode."""
        # remove existing listeners
        for unsub in self.pvEvents:
            unsub()
        self.pvEvents = []

        # battery balance options; empty or invalid values give the defaults
        self.pv_forecast_entity = data.get(CONF_PV_FORECAST) or None
        self.primary_capacity = _number_option(data, CONF_PV_CAPACITY, SmartMode.PRIMARY_CAPACITY)
        self.primary_power = _number_option(data, CONF_PV_POWER, SmartMode.PRIMARY_POWER)
        self.primary_min_soc = _number_option(data, CONF_PV_MIN_SOC, SmartMode.PRIMARY_MIN_SOC)
        self.forecast_next = None  # classify the forecast again with the new options

        # units used to mirror each configured PV sensor as an integration sensor
        pv_units = {
            "pv_dcpower": ("W", "power"),
            "pv_load": ("W", "power"),
            "pv_meter": ("W", "power"),
            "pv_battery": ("W", "power"),
            "pv_soc": ("%", "battery"),
            "pv_max_soc": ("%", None),
        }

        # map each configured entity to the attribute that caches its latest value
        self.pv_entities: dict[str, str] = {}
        for conf, attr in (
            (CONF_PV_DCPOWER, "pv_dcpower"),
            (CONF_PV_LOAD, "pv_load"),
            (CONF_PV_METER, "pv_meter"),
            (CONF_PV_BATTERY, "pv_battery"),
            (CONF_PV_SOC, "pv_soc"),
            (CONF_PV_MAX_SOC, "pv_max_soc"),
        ):
            entity_id = data.get(conf)
            if not entity_id:
                continue
            self.pv_entities[entity_id] = attr
            # mirror the configured sensor so its value is visible on the manager device
            if attr not in self.pv_sensors:
                uom, deviceclass = pv_units[attr]
                self.pv_sensors[attr] = ZendureSensor(self, attr, None, uom, deviceclass, "measurement")
            # seed the cache with the current state if available
            if (state := self.hass.states.get(entity_id)) is not None:
                try:
                    value = float(state.state)
                    setattr(self, attr, value)
                    self.pv_sensors[attr].update_value(value)
                except (ValueError, TypeError):
                    pass

        if self.pv_entities:
            _LOGGER.debug("Tracking primary PV sensors: %s", self.pv_entities)
            self.pvEvents.append(async_track_state_change_event(self.hass, list(self.pv_entities), self._pv_changed))

    def update_balance(self, now: datetime) -> None:
        """Decide which battery system charges and discharges first. `now` must be timezone-aware."""
        # house load without the Zendure devices: what the primary system supplies, minus what they take from the home, plus what they give to it
        # only online devices count: an offline one reports stale values; a negative sample (sensors out of step) counts as 0
        load: float | None = None
        if self.pv_load is not None:
            online = [d for d in self.devices if d.online]
            house = self.pv_load - sum(d.homeInput.asInt for d in online) + sum(d.homeOutput.asInt for d in online)
            if math.isfinite(house):
                load = max(0.0, house)
                self.load_tracker.add(now, load)

        # weekly full charge of the primary battery; the first start counts as done
        # (a primary battery limited below 99 % is full one point below its maximum SoC, like in the surplus mode)
        max_soc = self.pv_max_soc or 100
        last = self.lastFullCharge.native_value
        due = last is not None and full_charge_due(last, now)
        if due and self.pv_soc is not None and self.pv_soc >= min(SmartMode.PRIMARY_FULL_SOC, max_soc - SmartMode.SURPLUS_SOCFULL_MARGIN):
            self.lastFullCharge.update_value(now)
            due = False
        elif last is None and self.lastFullCharge.hass is not None:
            self.lastFullCharge.update_value(now)

        # fill levels between the minimum and maximum SoC
        fill_s = fill_level(self.pv_soc, self.primary_min_soc, max_soc)
        # a device without a reported SoC counts like an offline one (asNumber would read 0 %)
        packs = [
            Pack(d.electricLevel.asNumber, d.minSoc.asNumber, d.socSet.asNumber, d.kWh, -d.charge_limit)
            for d in self.devices
            if d.online and d.electricLevel.native_value is not None
        ]
        fill_z = zendure_fill(packs)

        # classify the rest of today from the solar forecast
        if self.forecast_next is None or now >= self.forecast_next:
            self.forecast_next = now + SmartMode.FORECAST_INTERVAL
            stage, surplus, peak = Stage.NONE, None, None
            state = self.hass.states.get(self.pv_forecast_entity) if self.pv_forecast_entity else None
            slots = forecast_slots(state.attributes.get("watts"), now) if state is not None else None
            mean, base = self.load_tracker.mean(), self.load_tracker.base()
            if mean is None or base is None:
                mean = base = load
            if slots is not None and self.pv_soc is not None and mean is not None and base is not None:
                free_primary = max(0, max_soc - self.pv_soc) / 100 * self.primary_capacity
                free_zendure = sum(max(0, p.max_soc - p.soc) / 100 * p.kwh for p in packs)
                zendure_power = sum(p.charge_power for p in packs)
                stage, surplus, peak = classify(slots, mean, base, free_primary, free_zendure, self.primary_power, zendure_power)
            if stage == Stage.NONE:
                self.forecast_next = now + SmartMode.FORECAST_RETRY  # no forecast yet: its sensor may load after this integration
            self.stage_filter.update(stage)
            self.forecastSurplus.update_value(surplus)
            self.forecastPeak.update_value(None if peak is None else round(peak))

        lead = lead_for(self.stage_filter.value, due, self.primaryLead.asNumber)

        # without both fill levels the priority falls back to the behavior without balancing
        charge = discharge = None
        if fill_s is not None and fill_z is not None:
            charge = charge_choice(fill_s, fill_z, lead, self.charge_hold.value)
            discharge = discharge_choice(fill_s, fill_z, self.discharge_hold.value)
        self.charge_hold.update(charge, now)
        # an empty primary battery cannot cover the load: the Zendure discharges first at once, without the hold
        if fill_s is not None and fill_s <= SmartMode.PRIMARY_EMPTY_FILL:
            discharge = None
        self.discharge_hold.update(discharge, now)

        self.forecastStage.update_value(self.stage_filter.value.value)
        self.primaryLeadActive.update_value(lead)
        self.primaryFill.update_value(None if fill_s is None else round(fill_s))
        self.zendureFill.update_value(None if fill_z is None else round(fill_z))
        self.chargePriority.update_value(self.charge_hold.value.value)
        self.dischargePriority.update_value(self.discharge_hold.value.value)

    def writeSimulation(self, time: datetime, p1: int) -> None:
        if Path("simulation.csv").exists() is False:
            with Path("simulation.csv").open("w") as f:
                f.write(
                    "Time;P1;Operation;Battery;Solar;Home;SetPoint;--;"
                    + ";".join(
                        [
                            f"bat;Prod;Home;{
                                json.dumps(
                                    DeviceSettings(
                                        d.name,
                                        d.fuseGrp.name,
                                        d.charge_limit,
                                        d.discharge_limit,
                                        d.maxSolar,
                                        d.kWh,
                                        d.socSet.asNumber,
                                        d.minSoc.asNumber,
                                    ),
                                    default=vars,
                                )
                            }"
                            for d in self.devices
                        ]
                    )
                    + "\n"
                )

        with Path("simulation.csv").open("a") as f:
            data = ""
            tbattery = 0
            tsolar = 0
            thome = 0

            for d in self.devices:
                tbattery += (pwr_battery := d.batteryOutput.asInt - d.batteryInput.asInt)
                tsolar += (pwr_solar := d.solarInput.asInt)
                thome += (pwr_home := d.homeOutput.asInt - d.homeInput.asInt)
                data += f";{pwr_battery};{pwr_solar};{pwr_home};{d.electricLevel.asInt}"

            f.write(f"{time};{p1};{self.operation};{tbattery};{tsolar};{thome};{self.manualpower.asNumber};" + data + "\n")

    async def _p1_changed(self, event: Event[EventStateChangedData]) -> None:
        # exit if there is nothing to do
        if not self.hass.is_running or not self.hass.is_running or (new_state := event.data["new_state"]) is None:
            return

        try:  # convert the state to a float
            p1 = int(self.p1_factor * float(new_state.state))
        except ValueError:
            return
        self.surplus_seen_input = self.devices_input()

        # Get time & update simulation
        time = datetime.now()
        if ZendureManager.simulation:
            self.writeSimulation(time, p1)

        # Check for fast delay
        if time < self.zero_fast:
            self.p1_history.append(p1)
            return

        # calculate the standard deviation
        if len(self.p1_history) > 1:
            avg = int(sum(self.p1_history) / len(self.p1_history))
            stddev = SmartMode.P1_STDDEV_FACTOR * max(SmartMode.P1_STDDEV_MIN, sqrt(sum([pow(i - avg, 2) for i in self.p1_history]) / len(self.p1_history)))
            if isFast := abs(p1 - avg) > stddev or abs(p1 - self.p1_history[0]) > stddev:
                self.p1_history.clear()
        else:
            isFast = False
        self.p1_history.append(p1)
        self.p1_last = p1

        # check minimal time between updates
        if isFast or time > self.zero_next:
            await self._run_distribution(p1, isFast, time)

    async def _pv_changed(self, event: Event[EventStateChangedData]) -> None:
        """Handle a state change of one of the primary PV system sensors."""
        if not self.hass.is_running or (new_state := event.data["new_state"]) is None:
            return
        if (attr := self.pv_entities.get(new_state.entity_id)) is None:
            return
        try:
            value = float(new_state.state)
            setattr(self, attr, value)
        except (ValueError, TypeError):
            return
        self.surplus_seen_input = self.devices_input()

        # mirror the value and keep the live surplus margin up to date (independent of mode)
        if (sensor := self.pv_sensors.get(attr)) is not None:
            sensor.update_value(value)
        if self.pv_dcpower is not None and self.pv_load is not None:
            self.surplusMargin.update_value(int(self.pv_dcpower - self.pv_load))

        # only the solar surplus mode reacts to the primary PV sensors
        if self.operation != ManagerMode.SOLAR_SURPLUS:
            return

        # a fresh reading arrived: allow the next probing step
        self.surplus_dirty = True
        time = datetime.now()
        # zero_fast is set to datetime.max while a distribution is running -> avoid reentrancy
        if time < self.zero_fast:
            return
        if time > self.zero_next:
            await self._run_distribution(self.p1_last, False, time)

    async def _run_distribution(self, p1: int, isFast: bool, time: datetime) -> None:
        """Reset the per-cycle state and run the power distribution."""
        try:
            # prevent updates during power distribution changes
            self.zero_fast = datetime.max
            self.charge.clear()
            self.charge_limit = 0
            self.charge_optimal = 0
            self.charge_weight = 0
            self.discharge.clear()
            self.discharge_bypass = 0
            self.discharge_limit = 0
            self.discharge_optimal = 0
            self.discharge_produced = 0
            self.discharge_weight = 0
            self.idle.clear()
            self.idle_lvlmax = 0
            self.idle_lvlmin = 100
            self.produced = 0
            for fg in self.fuseGroups:
                fg.initPower = True
            await self.powerChanged(p1, isFast, time)
        except Exception as err:
            _LOGGER.error(err)
            _LOGGER.error(traceback.format_exc())

        time = datetime.now()
        self.zero_next = time + timedelta(seconds=SmartMode.TIMEZERO)
        self.zero_fast = time + timedelta(seconds=SmartMode.TIMEFAST)

    async def powerChanged(self, p1: int, isFast: bool, time: datetime) -> None:
        """Return the distribution setpoint."""
        availableKwh = 0
        setpoint = p1
        power = 0
        totalStoredkWh = 0
        onlinekWh = 0

        for d in self.devices:
            if await d.power_get():
                # get power production
                d.pwr_produced = min(0, d.batteryOutput.asInt + d.homeInput.asInt - d.batteryInput.asInt - d.homeOutput.asInt)
                if d.state == DeviceState.SOCFULL and -d.solarInput.asInt < d.pwr_produced:
                    d.pwr_produced = -d.solarInput.asInt
                self.produced -= d.pwr_produced

                # only positive pwr_offgrid must be taken into account, negative values count a solarInput
                if (home := -d.homeInput.asInt + max(0, d.pwr_offgrid)) < 0:
                    self.charge.append(d)
                    self.charge_limit += d.fuseGrp.charge_limit(d)
                    self.charge_optimal += d.charge_optimal
                    self.charge_weight += d.pwr_max * (100 - d.electricLevel.asInt)
                    # Credit only the portion of homeInput that reaches the battery; AC
                    # drawn but not stored is real demand on the home bus, not surplus.
                    setpoint -= min(d.homeInput.asInt, d.batteryInput.asInt)
                # SOCEMPTY means, it could not discharge the battery, but it is still possible to feed into the home using solarpower or offGrid
                elif (home := d.homeOutput.asInt) > 0:
                    self.discharge.append(d)
                    # Cap the bypass at the homeOutput actually added to the setpoint for this
                    # device: pwr_produced can exceed homeOutput (internal trickle charge, sensor
                    # skew), and subtracting more than was added fabricates a phantom negative
                    # setpoint — the root cause of #1151.
                    if d.state == DeviceState.SOCFULL and d.exports_bypass:
                        self.discharge_bypass += min(-d.pwr_produced, home)
                    self.discharge_limit += d.fuseGrp.discharge_limit(d)
                    self.discharge_optimal += d.discharge_optimal
                    self.discharge_produced -= d.pwr_produced
                    self.discharge_weight += d.pwr_max * d.electricLevel.asInt
                    setpoint += home

                else:
                    self.idle.append(d)
                    self.idle_lvlmax = max(self.idle_lvlmax, d.electricLevel.asInt)
                    self.idle_lvlmin = min(self.idle_lvlmin, d.electricLevel.asInt if d.state != DeviceState.SOCFULL else 100)

                availableKwh += d.actualKwh
                power += d.pwr_offgrid + home + d.pwr_produced
                totalStoredkWh += d.electricLevel.asNumber / 100 * d.kWh
                onlinekWh += d.kWh

        # Update the power entities
        self.power.update_value(power)
        self.availableKwh.update_value(availableKwh)
        self.globalSoc.update_value((totalStoredkWh / onlinekWh * 100) if onlinekWh > 0 else 0)

        # Bypass production of SOCFULL devices is non-dispatchable: it keeps flowing
        # to the home regardless of the distribution (power_charge skips devices with
        # byPass > 0). Remove it from the dispatchable setpoint. Because the per-device
        # bypass is capped at its homeOutput contribution, this subtraction can never
        # push the setpoint below "p1 - real charge credits": with no device charging
        # and p1 >= 0, the result stays >= 0 — the #1151 guarantee holds structurally.
        setpoint -= self.discharge_bypass

        # Update power distribution.
        _LOGGER.info("P1 ======> p1:%s isFast:%s, setpoint:%sW stored:%sW", p1, isFast, setpoint, self.produced)
        match self.operation:
            case ManagerMode.MATCHING:
                if setpoint < 0:
                    await self.power_charge(setpoint, time)
                else:
                    await self.power_discharge(setpoint)

            case ManagerMode.MATCHING_DISCHARGE:
                # The primary battery regulates the same meter to zero. Half steps: its readings lag
                # behind the Zendure output.
                # Zendure priority: the Zendure covers the load, including the primary's discharge, and
                # never charges the primary battery.
                # Primary priority: the primary covers the load up to its power minus a margin (never below 0,
                # otherwise the Zendure would charge the primary battery); the Zendure takes what exceeds that.
                # The Zendure gives back at most PRIMARY_GIVE_BACK per reading (more only while it charges the
                # primary battery): a primary battery that cannot deliver, e.g. an almost empty one, would
                # otherwise leave the whole difference to the grid.
                if self.pv_battery is not None:
                    if self.discharge_hold.value == Priority.PRIMARY:
                        threshold = max(0, self.primary_power - SmartMode.PRIMARY_POWER_MARGIN)
                        setpoint += max(
                            int((self.pv_battery - threshold) / 2),
                            int(min(0, self.pv_battery) / 2) - SmartMode.PRIMARY_GIVE_BACK,
                        )
                    else:
                        setpoint += int(self.pv_battery / 2)
                # Discharge to cover demand and always pass through available solar; never charge
                await self.power_discharge(max(self.produced, setpoint))

            case ManagerMode.MATCHING_CHARGE | ManagerMode.STORE_SOLAR:
                # Allow discharge of produced power in MATCHING_CHARGE-Mode, otherwise only charge
                # d.pwr_produced is negative, but self.produced is positive
                if setpoint > 0 and self.produced > SmartMode.POWER_START and self.operation == ManagerMode.MATCHING_CHARGE:
                    await self.power_discharge(min(self.produced, setpoint))
                else:
                    await self.power_charge(min(0, setpoint), time)

            case ManagerMode.SOLAR_SURPLUS:
                await self.power_surplus(p1, time)

            case ManagerMode.MANUAL:
                # Manual power into or from home
                if (setpoint := int(self.manualpower.asNumber)) > 0:
                    await self.power_discharge(setpoint)
                else:
                    await self.power_charge(setpoint, time)

            case ManagerMode.OFF:
                self.operationstate.update_value(ManagerState.OFF.value)

    async def power_charge(self, setpoint: int, time: datetime) -> None:
        """Charge devices."""
        _LOGGER.info("Charge => setpoint %sW", setpoint)

        # stop discharging devices
        for d in self.discharge:
            # avoid stopping bypassing devices
            if d.byPass.asInt > 0:
                continue
            # avoid gridOff device to use power from the grid
            await d.power_discharge(0 if d.pwr_offgrid == 0 else -10)

        # prevent hysteria
        if self.charge_time > time:
            if self.charge_time == datetime.max:
                self.charge_time = time + timedelta(seconds=2 if (time - self.charge_last).total_seconds() > 300 else 60)
                self.charge_last = self.charge_time
                self.pwr_low = 0
            setpoint = 0
        self.operationstate.update_value(ManagerState.CHARGE.value if setpoint < 0 else ManagerState.IDLE.value)

        # distribute charging devices
        dev_start = min(0, setpoint - self.charge_optimal * 2) if setpoint < -SmartMode.POWER_START else 0
        limit = self.charge_limit
        setpoint = max(limit, setpoint)
        for i, d in enumerate(sorted(self.charge, key=lambda d: d.electricLevel.asInt, reverse=True)):
            # Weight per device: pwr_max * remaining capacity (100 - SOC%).
            # Devices with lower SOC get a larger share of the charge power.
            # Guard against division by zero: charge_weight can be 0 when all
            # remaining devices are at 100% SOC (nothing left to charge) or when
            # it drops to 0 mid-iteration after subtracting previous devices.
            device_weight = d.pwr_max * (100 - d.electricLevel.asInt)
            if self.charge_weight != 0:
                pwr = int(setpoint * device_weight / self.charge_weight)
            else:
                # all remaining devices at 100% SOC — skip charging
                pwr = 0
            self.charge_weight -= device_weight

            # adjust the limit, make sure we have 'enough' power to charge
            limit -= d.pwr_max
            pwr = max(pwr, setpoint, d.pwr_max)
            if limit > setpoint - pwr:
                pwr = max(setpoint - limit, setpoint, d.pwr_max)

            # make sure we have devices in optimal working range
            if len(self.charge) > 1 and i == 0:
                self.pwr_low = 0 if (delta := d.charge_start * 1.5 - pwr) >= 0 else self.pwr_low + int(-delta)
                pwr = 0 if self.pwr_low < d.charge_optimal else pwr

            setpoint -= await d.power_charge(pwr)
            dev_start += -1 if pwr != 0 and d.electricLevel.asInt > self.idle_lvlmin + 3 else 0

        # start idle device if needed
        if dev_start < 0 and len(self.idle) > 0:
            self.idle.sort(key=lambda d: d.electricLevel.asInt, reverse=False)
            for d in self.idle:
                # offGrid device need to be started with at least their offgrid power, otherwise they will not be recognized as charging
                # but should not be started with more than pwr_offgrid if they are full
                # if a offGrid device need to be started, the output power is set to 0 and it take all offGrid power from grid
                start_pwr = SmartMode.POWER_START
                await d.power_charge(-start_pwr - max(0, d.pwr_offgrid) if d.state != DeviceState.SOCFULL else -max(0, d.pwr_offgrid))
                if (dev_start := dev_start - d.charge_optimal * 2) >= 0:
                    break
            self.pwr_low: int = 0

    async def power_discharge(self, setpoint: int) -> None:
        """Discharge devices."""
        _LOGGER.info("Discharge => setpoint %sW", setpoint)
        self.operationstate.update_value(ManagerState.DISCHARGE.value if setpoint > 0 and self.discharge else ManagerState.IDLE.value)

        # reset hysteria time
        if self.charge_time != datetime.max:
            self.charge_time = datetime.max
            self.pwr_low = 0

        # stop charging devices
        for d in self.charge:
            # SF 2400 may show more gridInputPower than offGridPower and will be recognized as charging, so set power to 10 instead of 0
            await d.power_discharge(0 if max(0, d.pwr_offgrid) == 0 else 10)

        # distribute discharging devices, use produced power first, before adding another device
        dev_start = max(0, setpoint - self.discharge_optimal * SmartMode.DISCHARGE_START - self.discharge_produced) if setpoint > SmartMode.POWER_START else 0
        solaronly = self.discharge_produced >= setpoint
        limit = self.discharge_produced if solaronly else self.discharge_limit
        setpoint = min(limit, setpoint)
        for i, d in enumerate(sorted(self.discharge, key=lambda d: d.electricLevel.asInt, reverse=False)):
            # Weight per device: pwr_max * SOC%. Devices with higher SOC get a
            # larger share of the discharge power.
            # Guard against division by zero: discharge_weight can be 0 when all
            # remaining devices are at 0% SOC, or when it drops to 0 mid-iteration.
            # In that case, distribute the remaining setpoint evenly across the
            # remaining devices so they can still pass through solar production.
            device_weight = d.pwr_max * d.electricLevel.asInt
            if self.discharge_weight != 0:
                pwr = int(setpoint * device_weight / self.discharge_weight)
            elif len(self.discharge) > i:
                pwr = int(setpoint / (len(self.discharge) - i))
            else:
                pwr = 0
            # SOCFULL devices should only pass through solar, not drain battery
            if pwr < -d.pwr_produced and d.state == DeviceState.SOCFULL:
                pwr = -d.pwr_produced
            self.discharge_weight -= device_weight

            # adjust the limit, make sure we have 'enough' power to discharge
            limit -= -d.pwr_produced if solaronly else d.pwr_max
            if limit < setpoint - pwr:
                pwr = max(setpoint - limit, 0 if d.state != DeviceState.SOCFULL else -d.pwr_produced)
            pwr = min(pwr, setpoint, d.pwr_max)

            # make sure we have devices in optimal working range: stop the lowest device once the total setpoint
            # (still undivided for i == 0) drops below DISCHARGE_STOP x the optimal power of the remaining devices;
            # another device starts above DISCHARGE_START x optimal (hysteresis). The total, not the device's share,
            # decides, so the thresholds do not shift with the SoC weighting.
            if len(self.discharge) > 1 and i == 0 and d.state != DeviceState.SOCFULL:
                stop_at = (self.discharge_optimal - d.discharge_optimal) * SmartMode.DISCHARGE_STOP
                self.pwr_low = 0 if (delta := stop_at - setpoint) <= 0 else self.pwr_low + int(delta)
                pwr = 0 if self.pwr_low > d.discharge_optimal else pwr

            setpoint -= await d.power_discharge(pwr)
            dev_start += 1 if pwr != 0 and d.electricLevel.asInt + 3 < self.idle_lvlmax else 0

        # start idle device if needed
        if dev_start > 0 and len(self.idle) > 0:
            self.idle.sort(key=lambda d: d.electricLevel.asInt, reverse=True)
            for d in self.idle:
                if d.state != DeviceState.SOCEMPTY:
                    await d.power_discharge(SmartMode.POWER_START)
                    if (dev_start := dev_start - d.discharge_optimal * 2) <= 0:
                        break
            self.pwr_low: int = 0

    def devices_input(self) -> int:
        """Return the power the devices currently take from the home grid."""
        return sum(d.homeInput.asInt for d in self.devices if d.online)

    async def power_surplus(self, p1: int, time: datetime) -> None:
        """Charge from the PV surplus of the primary system.

        Charge priority "primary": its DC-coupled battery goes first, the Zendure only takes the grid
        feed-in above a small reserve. Charge priority "zendure": the Zendure takes the primary battery's
        charge power as well (it charges first) and the primary battery gets what is left.
        """
        # While the primary battery is not full and goes first, the Zendure only takes the grid feed-in above a
        # small reserve (surplus_offset); when the Zendure goes first it also takes the primary battery's charge
        # power. In both cases it gives power back as soon as there is nothing left to take.
        # A curtailing inverter (primary battery full, no/limited feed-in) throttles its
        # production down to the load, so TotalDC - Load is ~0 and hides the available surplus.
        # Therefore, while the primary battery is full and not being loaded, the charge target is
        # probed upward step by step ("herantasten") so the inverter ramps production up; as soon
        # as the primary battery starts discharging (or the grid is imported from) we took too much
        # and back off. Each step is advanced only on a fresh reading after the settle time.

        # without the primary PV sensors we can only cover the base load via the grid meter
        if self.pv_dcpower is None or self.pv_load is None:
            await self.power_discharge(max(0, p1))
            return

        # the primary battery counts as full at its configured maximum SoC (e.g. limited to 90 % in the inverter)
        full_soc = (100 if self.pv_max_soc is None else self.pv_max_soc) - SmartMode.SURPLUS_SOCFULL_MARGIN

        # advance the probing step only on a fresh reading; backing off is allowed sooner than probing upwards
        if self.surplus_dirty and time > self.surplus_next_down:
            margin = int(self.pv_dcpower - self.pv_load)

            # The primary battery is DC-coupled and charges before the inverter feeds anything into the
            # grid. With the primary first (charge priority), only the feed-in above the reserve is surplus it
            # cannot take; the reserve keeps a small feed-in as feedback that it is still charging at its limit.
            # With the Zendure first, the primary battery's charge power counts as surplus as well, the reserve
            # still applies to the sum. When the primary battery is full nothing is reserved.
            primary_full = (self.pv_soc is not None and self.pv_soc >= full_soc) or (
                self.pv_soc is None and self.pv_battery is not None and abs(self.pv_battery) < SmartMode.SURPLUS_DEADBAND and margin > 0
            )
            eff_offset = 0 if primary_full else int(self.surplus_offset.asNumber)
            # grid meter: positive = import, negative = feed-in
            feed_in = max(0, -p1)
            # when the Zendure charges first, the primary battery's charge power is also available to it
            charging = max(0, -int(self.pv_battery or 0)) if self.charge_hold.value == Priority.ZENDURE else 0
            available = feed_in + charging

            # feedback that we took too much: the primary battery discharging (neg = charging) plus grid import
            overshoot = max(0, int(self.pv_battery or 0)) + max(0, p1)
            if overshoot <= SmartMode.SURPLUS_DEADBAND:
                overshoot = 0

            if overshoot > 0:
                # primary battery is loaded / grid import -> reduce the target to what the devices took when these
                # readings were taken, minus the overshoot. The target is absolute, so a second reading of the same
                # state does not cut again, and the devices lagging behind the target cannot wind it down to 0.
                # device reports can lag behind the actual draw, so the current device input is the base as well
                base = max(self.surplus_seen_input, self.devices_input())
                step = min(0, base - overshoot - self.surplus_charge)
            elif primary_full:
                # primary battery full and not loaded -> probe upward to harvest the curtailed surplus
                step = max(margin - eff_offset, int(self.surplus_probe.asNumber))
            elif available >= eff_offset + SmartMode.SURPLUS_DEADBAND:
                # primary battery charges at its limit and the rest is fed in -> take the feed-in above the reserve
                # (plus, when the Zendure charges first, the primary battery's charge power)
                step = available - eff_offset
            elif available > 0:
                # feed-in (plus primary charge power when the Zendure goes first) inside the band: hold;
                # below the reserve: give back proportionally
                step = min(0, available - eff_offset)
            else:
                # no feed-in and no primary charge power to take: the Zendure may be drawing from the primary
                # battery -> give power back.
                # DC - Load is not used here, it contains the inverter losses and would ramp the Zendure up.
                step = -eff_offset - int(self.surplus_probe.asNumber)

            max_charge = -sum(d.charge_limit for d in self.devices if d.online)

            self.surplusMargin.update_value(margin)
            self.surplusEffOffset.update_value(eff_offset)
            self.surplusPrimaryFull.update_value(1 if primary_full else 0)

            # probing upwards must wait for the full settle time, otherwise keep the fresh reading for the next run
            if step > 0 and time <= self.surplus_next:
                pass
            else:
                if abs(step) >= SmartMode.SURPLUS_DEADBAND:
                    self.surplus_charge = max(0, min(self.surplus_charge + step, max_charge))
                    _LOGGER.info(
                        "Surplus => margin:%sW reserve:%sW available:%sW priority:%s overshoot:%sW step:%sW target:%sW battery:%s meter:%s",
                        margin,
                        eff_offset,
                        available,
                        self.charge_hold.value,
                        overshoot,
                        step,
                        self.surplus_charge,
                        self.pv_battery,
                        self.pv_meter,
                    )

                self.surplus_dirty = False
                self.surplus_next = time + SmartMode.SURPLUS_SETTLE
                self.surplus_next_down = time + SmartMode.SURPLUS_SETTLE_DOWN

        self.surplusTarget.update_value(self.surplus_charge)

        if self.surplus_charge > 0:
            self.surplus_last_charge = time
            await self.power_charge(-self.surplus_charge, time)
        elif p1 > SmartMode.POWER_START and time > self.surplus_last_charge + SmartMode.SURPLUS_HOLD:
            await self.power_discharge(p1)
        else:
            # Stay in charge mode at 0 W: a cloud dip only lasts seconds, and switching to discharge mode
            # flips the AC mode and restarts the charge hysteresis (60 s without charging afterwards).
            await self.power_charge(0, time)
