"""An unreachable zenSDK device must go offline and must not slow down the power distribution."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from custom_components.zendure_ha.const import DeviceState, SmartMode


class _Response:
    async def text(self) -> str:
        return json.dumps({"properties": {"electricLevel": 42}})


class _Session:
    """Stand-in for the aiohttp session: counts requests and fails while the device is unreachable."""

    def __init__(self) -> None:
        self.reachable = True
        self.requests = 0

    async def get(self, *_args, **_kwargs) -> _Response:  # noqa: ANN002, ANN003
        self.requests += 1
        if not self.reachable:
            raise TimeoutError
        return _Response()

    post = get


@pytest.fixture
async def device(zensdk_device):  # noqa: ANN001, ANN201
    zensdk_device.session = _Session()
    zensdk_device.connection._attr_current_option = "zenSDK"  # noqa: SLF001
    zensdk_device.fuseGroup._attr_current_option = "group2400"  # noqa: SLF001
    # sensors ignore updates without hass; the device is not added to a platform here
    zensdk_device.connectionStatus.hass = SimpleNamespace(loop=SimpleNamespace(is_running=lambda: False))
    zensdk_device.kWh = 5.28
    zensdk_device.socSet.update_value(100)
    await zensdk_device.dataRefresh(0)
    zensdk_device.setStatus()
    assert zensdk_device.online
    return zensdk_device


async def _fail(device, cycles: int) -> None:  # noqa: ANN001
    device.session.reachable = False
    for _ in range(cycles):
        await device.power_get()


async def test_unreachable_device_goes_offline(device) -> None:  # noqa: ANN001
    await _fail(device, SmartMode.HTTP_MAX_FAILURES)

    assert not device.online
    assert device.lastseen == datetime.min
    assert device.state == DeviceState.OFFLINE


async def test_offline_device_is_not_polled_by_the_distribution(device) -> None:  # noqa: ANN001
    """Every request to a dead device blocks the distribution of all devices until the timeout."""
    await _fail(device, SmartMode.HTTP_MAX_FAILURES)
    requests = device.session.requests

    await _fail(device, 5)

    assert device.session.requests == requests


async def test_single_failure_keeps_the_device_online(device) -> None:  # noqa: ANN001
    await _fail(device, SmartMode.HTTP_MAX_FAILURES - 1)
    assert device.online

    device.session.reachable = True
    await device.power_get()
    await _fail(device, SmartMode.HTTP_MAX_FAILURES - 1)

    assert device.online


async def test_failed_commands_count_as_failures(device) -> None:  # noqa: ANN001
    device.session.reachable = False
    for _ in range(SmartMode.HTTP_MAX_FAILURES):
        await device.charge(-500)

    assert not await device.power_get()
    assert not device.online


async def test_device_recovers_with_the_periodic_refresh(device) -> None:  # noqa: ANN001
    await _fail(device, SmartMode.HTTP_MAX_FAILURES)

    await device.dataRefresh(7)
    assert not device.online

    device.session.reachable = True
    await device.dataRefresh(8)

    assert device.online
    assert await device.power_get()
