"""Device-specific pack strategies, separate from transport and MQTT discovery."""
import asyncio
from typing import Awaitable, Callable, Optional, Protocol

from bluetti_mqtt.bluetooth import ParseError
from bluetti_mqtt.core import BluettiDevice, DeviceCommand, ReadHoldingRegisters, WriteSingleRegister

Exchange = Callable[[DeviceCommand], Awaitable[bytes]]
Publish = Callable[[dict], Awaitable[None]]


class PackPollingStrategy(Protocol):
    async def poll(self) -> None:
        ...


class AC60PackPolling:
    def __init__(self, device: BluettiDevice, exchange: Exchange, publish: Publish,
                 sleep=asyncio.sleep):
        self.device = device
        self.exchange = exchange
        self.publish = publish
        self.sleep = sleep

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
        main = await self._read(6000, 31)
        count = int.from_bytes(main[2:4], 'big')
        mask = int.from_bytes(main[4:6], 'big')
        if not 1 <= count <= 3 or not mask & 1 or mask & ~7 or bin(mask).count('1') != count:
            raise ParseError('Invalid AC60 connected pack map')
        # Internal pack last restores the ordinary selector without an extra read.
        slots = [slot for slot in (1, 2, 0) if mask & (1 << slot)]
        restored = False
        try:
            for slot in slots:
                parsed = await self._read_slot(slot)
                restored = slot == 0
                await self.publish(parsed)
        finally:
            if not restored:
                await self.publish(await self._read_slot(0))


# Strategy + factory: legacy models retain their existing polling path unchanged.
PACK_POLLERS = {'AC60': AC60PackPolling}


def create_pack_poller(device: BluettiDevice, exchange: Exchange,
                       publish: Publish) -> Optional[PackPollingStrategy]:
    factory = PACK_POLLERS.get(device.type)
    return factory(device, exchange, publish) if factory else None
