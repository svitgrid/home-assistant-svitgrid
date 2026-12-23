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

    def answer(self, command: str) -> bytes | str | None:
        return self.replies.get(command, "NAK")

    def _reply(self, request: bytes) -> bytes | None:
        command = request[:-3].decode("latin-1")
        if frame_request(command) != request:
            return None
        self.asked.append(command)
        reply = self.answer(command)
        return pi30_reply(reply) if isinstance(reply, str) else reply


def pi30_reply(text: str) -> bytes:
    return frame_request("(" + text)


QPIRI_6200 = (
    "230.0 27.0 230.0 50.0 27.0 6200 6200 48.0 46.0 44.0 56.4 "
    "54.0 2 30 060 0 1 1 1 01 0 0 54.0 0 1 46.0 10 44.0"
)
QPIRI_4200 = (
    "230.0 27.0 230.0 50.0 27.0 4200 4200 24.0 23.0 20.0 28.2 "
    "27.0 2 30 060 0 1 1 1 01 0 0 27.0 0 1 23.0 10 22.0"
)
_SETTERS = {
    "POP": 17, "PCP": 18, "MCHGC": 15, "MNCHGC": 15, "MUCHGC": 14, "PBCV": 9,
    "PBDV": 23, "PCVV": 11, "PBFT": 12, "PSDV": 10,
}  # fmt: skip


class AnernStick(Pi30Stick):
    """An Anern EVO that keeps what it is told, unless a test says otherwise.

    `on` maps a command, or the letters it begins with, to a function that is
    called in place of the inverter and returns the reply, as `replies` does.
    """

    def __init__(self, *a, qpiri=QPIRI_6200, qflag="EakuvxyzDbj", qid="96332309100452", **kw):
        super().__init__(*a, **kw)
        self.fields = qpiri.split()
        self.flags = qflag
        self.replies |= {"QMOD": "B", "QMCHGCR": "010 020 060 070", "QMUCHGCR": "002 010"}
        self.replies["QID"] = qid
        self.on: dict[str, object] = {}

    def _reply(self, request: bytes) -> bytes | None:
        if request[:4] == b"\x05\x06\x13\x99":
            self.asked.append("CSO")
            self.fields[17] = "0"
            return request
        return super()._reply(request)

    @property
    def setters(self) -> list[str]:
        return [c for c in self.asked if c[0] in "PM" or c == "CSO"]

    def answer(self, command: str) -> bytes | str | None:
        for start, handler in self.on.items():
            if command.startswith(start):
                return handler(command)
        if command == "QPIRI":
            return " ".join(self.fields)
        if command == "QFLAG":
            return self.flags
        return self.apply(command) or self.replies.get(command, "NAK")

    def apply(self, command: str) -> str | None:
        """Keeps the value of a setter. None for any other command."""
        letters = command.rstrip("0123456789.")
        if letters in _SETTERS:
            text = command[len(letters) :]
            place = _SETTERS[letters] - 1
            self.fields[place] = text if "." in text else str(int(text)).zfill(2)
            return "ACK"
        if command[:2] in ("PE", "PD") and len(command) == 3:
            on, off = self.flags[1:].split("D")
            on, off = on.replace(command[2], ""), off.replace(command[2], "")
            on, off = (on + command[2], off) if command[1] == "E" else (on, off + command[2])
            self.flags = f"E{on}D{off}"
            return "ACK"
        return None
