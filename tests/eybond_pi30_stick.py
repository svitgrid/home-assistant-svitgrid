"""An Anern's Wi-Fi stick for the bench of `eybond_bench` (svitgrid D-3743)."""

from __future__ import annotations

from custom_components.svitgrid.eybond_at.pi30_line import frame_request

from .eybond_bench import Stick

PN = "E50000200000000001"


class Pi30Stick(Stick):
    """A stick with a PI30 inverter. It never answers Modbus.

    `binary` picks its framing, and only a binary one can greet. `replies`
    changes single answers; None there is an inverter that says nothing,
    behind a stick that still answers for itself.
    """

    def __init__(self, name="anern", address="10.0.0.9", *, pn=PN, binary=True, greets=True, **kw):
        super().__init__(name, address, **kw)
        self.pn, self.binary, self.greets = pn, binary, greets
        self.asked: list[str] = []
        self.replies: dict[str, bytes | str | None] = {"QPI": "PI30", "QMN": "VMII-NXPW5KW"}
        self.answers_heartbeats = True

    def greet(self, connection):
        if self.binary and self.greets:
            connection.send(self._frame(1, 1, self.pn.encode()))

    @staticmethod
    def _frame(tid: int, function: int, payload: bytes) -> bytes:
        header = tid.to_bytes(2, "big") + b"\x01\x02" + (len(payload) + 2).to_bytes(2, "big")
        return header + bytes([0xFF, function]) + payload

    def received(self, connection, data):
        if self.binary:
            tid, function, payload = int.from_bytes(data[:2], "big"), data[7], data[8:]
            if len(data) != int.from_bytes(data[4:6], "big") + 6:
                return
            if function == 1 and self.answers_heartbeats:
                self.asked.append("heartbeat")
                connection.send(self._frame(tid, 1, self.pn.encode()))
            elif function == 4 and (reply := self._reply(payload)) is not None:
                connection.send(self._frame(tid, 4, reply))
        elif data.startswith(b"AT+"):
            self.asked.append(data.decode().strip())
            value = self.pn if data == b"AT+DTUPN?\r\n" else ""
            connection.send(data[:-3] + b":" + value.encode() + b"\r\n")
        elif data.endswith(b"\r") and (reply := self._reply(data)) is not None:
            connection.send(reply)

    def _reply(self, request: bytes) -> bytes | None:
        command = request[:-3].decode("latin-1")
        if frame_request(command) != request:
            return None
        self.asked.append(command)
        reply = self.replies.get(command, "NAK")
        return pi30_reply(reply) if isinstance(reply, str) else reply


def pi30_reply(text: str) -> bytes:
    return frame_request("(" + text)
