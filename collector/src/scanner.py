"""BLE scanner that discovers and reads Ruuvi sensor tags."""

from __future__ import annotations

import asyncio
import logging
import sys
from enum import StrEnum

from bleak import AdvertisementData, BleakScanner, BLEDevice

from config import AppConfig, ReadingsStore
from decoder import RuuviReading, decode_rawv2
from writer import MetricsWriter

if sys.platform == "linux":
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

logger = logging.getLogger(__name__)

RUUVI_COMPANY_ID = 0x0499
SCAN_START_TIMEOUT_SECONDS = 30
BLUEZ_CHECK_SECONDS = 15
DBUS_TIMEOUT_SECONDS = 5


async def _bluez_owner(bus: MessageBus) -> str:
    """Identify the running bluetoothd, even across a fast service restart."""
    async with asyncio.timeout(DBUS_TIMEOUT_SECONDS):
        reply = await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="GetNameOwner",
                signature="s",
                body=["org.bluez"],
            )
        )
    if reply.message_type == MessageType.ERROR:
        msg = f"Cannot determine BlueZ owner: {reply.error_name}"
        raise RuntimeError(msg)
    return reply.body[0]


class ScannerStatus(StrEnum):
    """Lifecycle state of the BLE scanner, reported by /api/health."""

    STARTING = "starting"
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"


class RuuviScanner:
    """Scan for Ruuvi BLE advertisements and forward readings."""

    def __init__(
        self,
        config: AppConfig,
        writer: MetricsWriter,
        readings: ReadingsStore,
    ) -> None:
        self._config = config
        self._writer = writer
        self._readings = readings
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Future[None]] = set()
        self.status = ScannerStatus.STARTING

    def update_config(self, config: AppConfig) -> None:
        """Apply a new configuration (e.g. after tag changes).

        Readings still queued in the writer follow the change, so a disabled
        or removed tag gets no more samples and a renamed tag's queued reading
        is not written under its old name.
        """
        self._config = config
        self._writer.update_tag_names(
            {mac: tag.name for mac, tag in config.enabled_tags_map.items()}
        )
        logger.info(
            "Scanner config updated: %d tags enabled",
            len(config.enabled_tags_map),
        )

    def _detection_callback(
        self, device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        raw = advertisement_data.manufacturer_data.get(RUUVI_COMPANY_ID)
        if raw is None:
            return

        reading = decode_rawv2(raw)
        if reading is None:
            return

        rssi = advertisement_data.rssi

        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._schedule_reading, reading, rssi)

    def _schedule_reading(self, reading: RuuviReading, rssi: int) -> None:
        # The task only updates in-memory state and hands the write to the
        # writer worker, so it finishes right away; keep a reference until then.
        task = asyncio.ensure_future(self._process_reading(reading, rssi))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process_reading(self, reading: RuuviReading, rssi: int) -> None:
        configured = {t.mac for t in self._config.tags}
        if await self._readings.update(reading.mac, reading, rssi, keep=configured):
            logger.info(
                "Discovered Ruuvi tag %s (%.1f\u00b0C, %.0f%% RH, %.2fV, RSSI %d dBm)",
                reading.mac,
                reading.temperature or 0,
                reading.humidity or 0,
                reading.battery_voltage or 0,
                rssi,
            )

        enabled = self._config.enabled_tags_map
        tag = enabled.get(reading.mac)
        if tag is not None:
            self._writer.submit(reading, tag.name, rssi=rssi)

    async def run(self) -> None:
        """Start the BLE scanner and process readings until cancelled.

        Errors are re-raised after marking the scanner failed, so the caller
        can shut the collector down and let the container restart it.
        """
        self._loop = asyncio.get_running_loop()
        self.status = ScannerStatus.STARTING
        logger.info("Starting BLE scan...")
        bus = None
        try:
            if sys.platform == "linux":
                bus = MessageBus(bus_type=BusType.SYSTEM)
                async with asyncio.timeout(DBUS_TIMEOUT_SECONDS):
                    await bus.connect()
            await self._scan(bus)
        except asyncio.CancelledError:
            self.status = ScannerStatus.STOPPED
            raise
        except Exception:
            self.status = ScannerStatus.FAILED
            raise
        finally:
            if bus is not None:
                bus.disconnect()

    async def _scan(self, bus: MessageBus | None) -> None:
        # A BlueZ restart silently drops discovery while Bleak stays alive.
        # Capture the owner before start() so a restart during startup counts.
        owner = await _bluez_owner(bus) if bus is not None else None
        scanner = BleakScanner(detection_callback=self._detection_callback)
        async with asyncio.timeout(SCAN_START_TIMEOUT_SECONDS):
            await scanner.start()
        self.status = ScannerStatus.RUNNING
        try:
            if bus is None:
                await asyncio.Event().wait()
                return
            while True:
                await asyncio.sleep(BLUEZ_CHECK_SECONDS)
                if await _bluez_owner(bus) != owner:
                    msg = "BlueZ restarted, BLE discovery session lost"
                    raise RuntimeError(msg)
        finally:
            logger.info("Stopping BLE scan...")
            try:
                async with asyncio.timeout(DBUS_TIMEOUT_SECONDS):
                    await scanner.stop()
            except Exception:
                logger.debug("Error stopping BLE scan", exc_info=True)
