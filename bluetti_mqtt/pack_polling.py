"""Device-specific pack strategies, separate from transport and MQTT discovery."""
import asyncio
import time
from typing import Awaitable, Callable, Optional, Protocol

from bluetti_mqtt.battery_flow import calculate_battery_flow, unavailable_battery_flow
from bluetti_mqtt.bluetooth import ParseError
from bluetti_mqtt.core import BluettiDevice, DeviceCommand, ReadHoldingRegisters, WriteSingleRegister

Exchange = Callable[[DeviceCommand], Awaitable[bytes]]
Publish = Callable[[dict], Awaitable[None]]


class PackPollingStrategy(Protocol):
    async def poll(self) -> None:
        ...


class AC60PackPolling:
    def __init__(self, device: BluettiDevice, exchange: Exchange, publish: Publish,
                 sleep=asyncio.sleep, max_sample_age=45):
        self.device = device
        self.exchange = exchange
        self.publish = publish
        self.sleep = sleep
        self.max_sample_age = max_sample_age

    async def _read(self, address: int, count: int) -> bytes:
        command = ReadHoldingRegisters(address, count)
        response = await self.exchange(command)
        if (len(response) != command.response_size() or response[:3] != bytes((1, 3, count * 2))
                or not command.is_valid_response(response)):
            raise ParseError('Invalid AC60 pack read response')
        return command.parse_response(response)

    async def _read_slot(self, slot: int) -> dict:
        # Hardware-validated app sequence: zero-based selector, three echoed writes.
        command = WriteSingleRegister(7000, slot)
        for _ in range(3):
            if await self.exchange(command) != bytes(command):
                raise ParseError('AC60 pack selector echo mismatch')
            await self.sleep(.1)
        await self.sleep(1.5)
        parsed = self.device.parse(6100, await self._read(6100, 100))
        if parsed.get('pack_num') != slot + 1:
            raise ParseError('AC60 returned a different or invalid battery pack')
        return parsed

    async def poll(self) -> None:
        try:
            await self._poll_packs()
        except Exception:
            await self.publish(unavailable_battery_flow('incomplete'))
            raise

    async def _poll_packs(self) -> None:
        main = await self._read(6000, 31)
        count = int.from_bytes(main[2:4], 'big')
        mask = int.from_bytes(main[4:6], 'big')
        if not 1 <= count <= 3 or not mask & 1 or mask & ~7 or bin(mask).count('1') != count:
            raise ParseError('Invalid AC60 connected pack map')
        # Internal pack last restores the ordinary selector without an extra read.
        slots = [slot for slot in (1, 2, 0) if mask & (1 << slot)]
        restored = False
        packs = []
        started = time.monotonic()
        try:
            for slot in slots:
                parsed = await self._read_slot(slot)
                restored = slot == 0
                packs.append(parsed)
                await self.publish(parsed)
        finally:
            if not restored:
                await self.publish(await self._read_slot(0))
        elapsed = time.monotonic() - started
        result = (calculate_battery_flow(packs) if elapsed <= self.max_sample_age
                  else unavailable_battery_flow('stale'))
        result['battery_flow_details']['sample_window_seconds'] = round(elapsed, 3)
        await self.publish(result)


# Strategy + factory: legacy models retain their existing polling path unchanged.
PACK_POLLERS = {'AC60': AC60PackPolling}


def create_pack_poller(device: BluettiDevice, exchange: Exchange,
                       publish: Publish, poll_interval: int = 15) -> Optional[PackPollingStrategy]:
    factory = PACK_POLLERS.get(device.type)
    return factory(device, exchange, publish, max_sample_age=max(30, 3 * poll_interval)) if factory else None
