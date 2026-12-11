"""AC60 V2 OTA, verified against BLUETTI Android 3.2.1 (1749).

ProtocolParse.S uses little *word* order, not little byte order. ConnectManager
i0/e/f0 uses XMODEM-1K data CRC, explicit NAK retries and a final EOT. This module
does not infer success from transmission progress; the caller verifies telemetry.
"""
import asyncio
import binascii
from collections import deque
import struct
import time

from bluetti_mqtt.cloud import CloudError
from bluetti_mqtt.core.commands import WriteMultipleRegisters
from bluetti_mqtt.core.utils import modbus_crc


def start_command(module, version, size, slot=0):
    if module not in (1, 2, 3, 7) or not 0 < size <= 32 * 1024 * 1024:
        raise CloudError('unsupported_ota_target')
    if (module in (1, 2, 3) and slot != 0) or (module == 7 and slot not in (1, 2)):
        raise CloudError('unsupported_ota_target')
    data = struct.pack('>HHHHHBB', 1, module, version & 0xffff, version >> 16,
                       (size + 1023) // 1024, 1 if module in (1, 2) else 2, slot)
    return bytes(WriteMultipleRegisters(700, data))


def data_packet(raw, index):
    if not 1 <= index <= (len(raw) + 1023) // 1024:
        raise CloudError('invalid_ota_packet')
    data = raw[(index - 1) * 1024:index * 1024].ljust(1024, b'\x1a')
    number = index & 255
    return bytes((2, number, 255 - number)) + data + binascii.crc_hqx(data, 0).to_bytes(2, 'big')


class OtaTrace:
    """Bounded, private wire evidence; never includes account or firmware bytes."""
    def __init__(self, limit=8192):
        self.events = deque(maxlen=limit)
        self.dropped = 0

    def __call__(self, event, **fields):
        if len(self.events) == self.events.maxlen:
            self.dropped += 1
        self.events.append(dict(at=time.time(), event=event, **fields))

    def snapshot(self):
        return {'dropped_events': self.dropped, 'events': list(self.events)}


class OtaTransfer:
    def __init__(self, write, notifications, progress, timeout=15, sleep=asyncio.sleep, trace=None):
        self.write = write
        self.notifications = notifications
        self.progress = progress
        self.timeout = timeout
        self.sleep = sleep
        self.buffer = bytearray()
        self.trace = trace

    def _trace(self, event, **fields):
        if self.trace:
            self.trace(event, **fields)

    async def _reply(self, allowed):
        self._trace('wait', allowed=sorted(value.hex() for value in allowed))
        try:
            return await asyncio.wait_for(self._receive(allowed), self.timeout)
        except asyncio.TimeoutError:
            self._trace('timeout', buffered_hex=self.buffer.hex())
            raise

    async def _receive(self, allowed):
        # Do not consume a byte from a Modbus frame as an XMODEM acknowledgement.
        while True:
            if not self.buffer:
                self.buffer.extend(await self.notifications.get())
                if not self.buffer:
                    continue
            if self.buffer[0] in (0x43, 6, 0x15, 0x18):
                reply = bytes(self.buffer[:1])
                del self.buffer[:1]
            elif self.buffer[0] == 1:
                while len(self.buffer) < 2:
                    self.buffer.extend(await self.notifications.get())
                function = self.buffer[1]
                if function & 0x80:
                    count = 5
                elif function == 3:
                    while len(self.buffer) < 3:
                        self.buffer.extend(await self.notifications.get())
                    if not 0 < self.buffer[2] <= 250 or self.buffer[2] % 2:
                        self._trace('invalid_frame', buffered_hex=self.buffer.hex())
                        raise CloudError('unexpected_ota_reply')
                    count = 5 + self.buffer[2]
                elif function == 0x10:
                    count = 8
                else:
                    self._trace('invalid_frame', buffered_hex=self.buffer.hex())
                    raise CloudError('unexpected_ota_reply')
                while len(self.buffer) < count:
                    self.buffer.extend(await self.notifications.get())
                reply = bytes(self.buffer[:count])
                del self.buffer[:count]
                if (modbus_crc(reply[:-2]).to_bytes(2, 'little') != reply[-2:]
                        or (reply[1] == 0x10 and reply[:6] != b'\x01\x10\x02\xbc\x00\x06')):
                    self._trace('invalid_frame', hex=reply.hex())
                    raise CloudError('unexpected_ota_reply')
            else:
                self._trace('invalid_frame', buffered_hex=self.buffer.hex())
                raise CloudError('unexpected_ota_reply')
            self._trace('reply', hex=reply.hex())
            if reply in allowed:
                return reply
            # A delayed normal read may arrive at the OTA handshake boundary.
            # Consume the entire CRC-checked frame, never its embedded ACK bytes.
            if reply[:2] == b'\x01\x03' and allowed == {b'C'}:
                self._trace('prior_read', hex=reply.hex())
                continue
            if reply and reply[0] == 1 and len(reply) >= 5 and reply[1] & 0x80:
                raise CloudError('ota_device_rejected')
            if reply not in (b'\x43',) and not (len(reply) == 8 and reply[:2] == b'\x01\x10'):
                raise CloudError('unexpected_ota_reply')

    async def send(self, start, raw):
        # Starting/rebooting an MCU is not retried blindly after a lost reply.
        self._trace('start', hex=start.hex(), firmware_bytes=len(raw))
        try:
            await self.write(start)
            await self._reply({b'C'})
            count = (len(raw) + 1023) // 1024
            for index in range(1, count + 1):
                packet = data_packet(raw, index)
                for attempt in range(10):
                    self._trace('packet', index=index, attempt=attempt + 1, bytes=len(packet))
                    await self.write(packet)
                    reply = await self._reply({b'\x06', b'\x15'})
                    if reply == b'\x06':
                        break
                    if attempt == 9:
                        raise CloudError('ota_packet_rejected')
                    await self.sleep(.2)
                await self.progress('transferring', round(index * 90 / count))
            await self.sleep(.1)
            self._trace('eot', hex='04')
            await self.write(b'\x04')
            # 0x18 denotes completion in BLUETTI's variant only after the full file.
            await self._reply({b'\x18', b'\x18\x18', b'\x43\x18', b'\x01\x81\x01\x81\x90'})
        except asyncio.TimeoutError:
            raise CloudError('ota_reply_timeout') from None
        await self.progress('verifying', 90)
