"""Tests for the reporting of the Aqara W600 quirk."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from zigpy.zcl import ClusterType, foundation
from zigpy.zcl.clusters.hvac import Thermostat
from zigpy.zcl.helpers import ReportingConfig

from zhaquirks.xiaomi.aqara import thermostat_aeu005 as w600

ROOM_FOR_REPORTS = 8
TEMPERATURE = Thermostat.AttributeDefs.local_temperature.id
SETPOINT = Thermostat.AttributeDefs.occupied_heating_setpoint.id
MODE = Thermostat.AttributeDefs.system_mode.id
FCC0 = w600.AqaraW600FCC0.cluster_id
ZHA_THERMOSTAT_REPORTS = (
    Thermostat.AttributeDefs.local_temperature,
    Thermostat.AttributeDefs.occupied_cooling_setpoint,
    Thermostat.AttributeDefs.occupied_heating_setpoint,
    Thermostat.AttributeDefs.unoccupied_cooling_setpoint,
    Thermostat.AttributeDefs.unoccupied_heating_setpoint,
    Thermostat.AttributeDefs.running_mode,
    Thermostat.AttributeDefs.running_state,
    Thermostat.AttributeDefs.system_mode,
    Thermostat.AttributeDefs.pi_cooling_demand,
    Thermostat.AttributeDefs.pi_heating_demand,
)


class Valve:
    """A W600 with room for a limited number of reporting configurations."""

    def __init__(self, device):
        """Answer the reads and reporting requests of all clusters."""
        self.table = []
        self.reads = []
        self.silent = False
        self.device = device
        self.thermostat = device.endpoints[1].in_clusters[Thermostat.cluster_id]
        self.fcc0 = device.endpoints[1].in_clusters[FCC0]
        self.spare = device.endpoints[2].in_clusters[Thermostat.cluster_id]
        self.bind = device.zdo.bind = AsyncMock(
            return_value=[foundation.Status.SUCCESS]
        )
        for cluster in (self.thermostat, self.fcc0, self.spare):
            self._answer(cluster)

    def _answer(self, cluster):
        endpoint_id, cluster_id = cluster.endpoint.endpoint_id, cluster.cluster_id

        async def configure(configs, **kwargs):
            refused = []
            for config in configs:
                key = (endpoint_id, cluster_id, config.attrid)
                if config.max_interval == 0xFFFF:
                    if key in self.table:
                        self.table.remove(key)
                elif key not in self.table:
                    if len(self.table) < ROOM_FOR_REPORTS:
                        self.table.append(key)
                    else:
                        refused.append(
                            foundation.ConfigureReportingResponseRecord(
                                status=foundation.Status.INSUFFICIENT_SPACE,
                                direction=0,
                                attrid=config.attrid,
                            )
                        )
            return [
                refused
                or [
                    foundation.ConfigureReportingResponseRecord(
                        status=foundation.Status.SUCCESS
                    )
                ]
            ]

        async def read(attribute_ids, *args, **kwargs):
            self.reads.append(
                (endpoint_id, cluster_id, [int(i) for i in attribute_ids])
            )
            if self.silent:
                raise TimeoutError
            return [[]]

        cluster._configure_reporting = configure
        cluster._read_attributes = read

    async def configure(self):
        """Configure reporting the way ZHA does, the unused endpoint first."""
        report = ReportingConfig(30, 900, 25)
        for cluster in (self.spare, self.thermostat):
            await cluster.bind()
            await cluster.configure_reporting_multiple(
                dict.fromkeys(ZHA_THERMOSTAT_REPORTS, report)
            )
        await self.fcc0.configure_reporting_multiple(
            {
                self.fcc0.find_attribute(attribute_id): report
                for attribute_id in (
                    w600.ATTR_THERMOSTAT_ENABLED,
                    w600.ATTR_SCHEDULE_ENABLED,
                    w600.ATTR_VALVE_POSITION_RAW,
                )
            }
        )


@pytest.fixture
async def valve(zigpy_device_from_v2_quirk):
    """Return a W600 with the quirk applied."""
    device = zigpy_device_from_v2_quirk(
        w600.AQARA,
        w600.MODEL,
        endpoint_ids=[1, 2],
        cluster_ids={
            1: {
                Thermostat.cluster_id: ClusterType.Server,
                FCC0: ClusterType.Server,
            },
            2: {Thermostat.cluster_id: ClusterType.Server},
        },
    )
    yield Valve(device)
    for callback in device._on_remove_callbacks:
        callback()


@pytest.mark.parametrize("full", [False, True])
async def test_essential_attributes_fit_in_the_reporting_table(valve, full):
    """The unused endpoint must not take the room of the measured temperature."""
    if full:
        valve.table.extend(
            (2, Thermostat.cluster_id, attribute.id)
            for attribute in ZHA_THERMOSTAT_REPORTS[:ROOM_FOR_REPORTS]
        )

    await valve.configure()

    assert sorted(valve.table) == [
        (1, Thermostat.cluster_id, TEMPERATURE),
        (1, Thermostat.cluster_id, SETPOINT),
        (1, Thermostat.cluster_id, MODE),
        (1, FCC0, w600.ATTR_THERMOSTAT_ENABLED),
    ]
    assert valve.bind.await_count == 1  # Endpoint 2 is not bound


async def test_nothing_is_sent_for_an_empty_request(valve):
    """An empty reporting request stays empty."""
    for cluster in (valve.spare, valve.thermostat, valve.fcc0):
        assert await cluster.configure_reporting_multiple({}) == {}
    assert valve.table == []


async def test_position_is_read_with_the_temperature(valve):
    """Read the position while the valve is awake, unless it was just received."""
    valve.thermostat.update_attribute(TEMPERATURE, 2100)
    valve.thermostat.update_attribute(TEMPERATURE, 2110)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert valve.reads == [(1, FCC0, [w600.ATTR_VALVE_POSITION_RAW])]


async def test_position_received_recently_is_not_read(valve):
    """A valve that reports its position on its own is left alone."""
    valve.fcc0.update_attribute(w600.ATTR_VALVE_POSITION_RAW, 12.5)
    valve.thermostat.update_attribute(TEMPERATURE, 2100)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert valve.reads == []


async def test_reporting_is_restored_after_silence(valve):
    """A valve that stopped reporting is read and configured again."""
    valve.thermostat._heard -= w600.W600_SILENCE

    valve.thermostat._look_for_silence()
    await valve.thermostat._asking

    assert (1, Thermostat.cluster_id, [TEMPERATURE, SETPOINT]) in valve.reads
    assert (1, FCC0, [w600.ATTR_VALVE_POSITION_RAW]) in valve.reads
    assert len(valve.table) == 4


async def test_reporting_valve_is_left_alone(valve):
    """Nothing is requested while temperatures arrive."""
    valve.thermostat._look_for_silence()
    assert valve.thermostat._asking is None
    assert valve.reads == []


async def test_silent_valve_is_asked_once_per_period(valve):
    """A valve that does not answer is not asked again before the next period."""
    valve.thermostat._heard -= w600.W600_SILENCE
    valve.silent = True
    valve.thermostat._look_for_silence()
    await valve.thermostat._asking
    asked = len(valve.reads)
    assert valve.table == []

    valve.thermostat._look_for_silence()
    await asyncio.sleep(0)
    assert len(valve.reads) == asked


async def test_unanswered_position_read_is_ignored(valve):
    """A valve that does not answer the position read raises nothing."""
    valve.silent = True
    await valve.thermostat._read_valve()
    assert valve.reads == [(1, FCC0, [w600.ATTR_VALVE_POSITION_RAW])]


async def test_removed_device_is_not_watched(valve):
    """Removing the device cancels the timer."""
    timer = valve.thermostat._silence
    for callback in valve.device._on_remove_callbacks:
        callback()
    assert timer.cancelled()
    assert valve.thermostat._silence is None


async def test_heat_reported_while_off_stays_off(valve):
    """The standard system mode is not trusted while the valve is turned off."""
    listener = MagicMock()
    valve.fcc0.update_attribute(w600.ATTR_THERMOSTAT_ENABLED, 1)
    valve.fcc0.update_attribute(w600.ATTR_THERMOSTAT_ENABLED, 0)
    assert valve.thermostat.get(MODE) == w600.SYS_OFF

    valve.thermostat.add_listener(listener)
    valve.thermostat.update_attribute(MODE, w600.SYS_HEAT)
    assert valve.thermostat.get(MODE) == w600.SYS_OFF
    assert all(
        call.args[1] == w600.SYS_OFF
        for call in listener.attribute_updated.mock_calls
        if call.args[0] == MODE
    )

    valve.fcc0.update_attribute(w600.ATTR_THERMOSTAT_ENABLED, 1)
    assert valve.thermostat.get(MODE) == w600.SYS_HEAT
