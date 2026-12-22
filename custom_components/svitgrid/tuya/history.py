"""The local readings of the Tuya Wi-Fi sockets (svitgrid D-4127).

On an island the app reads a socket's chart from Home Assistant over the LAN,
so the host keeps what it reads: the average power, voltage and current of
each 5-minute slot, for `retention` (8 days by default). Each socket keeps at
most `retention / SLOT` slots, so the store stays bounded however long the
host runs or however its clock jumps.

A slot starts on a multiple of 5 minutes of the UTC clock. The slot being
filled stays open until a sample of a later slot arrives; it is served as the
average so far.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

SLOT = timedelta(minutes=5)
_SLOT_S = int(SLOT.total_seconds())

# Rounding of the served averages: 0.1 W, 0.1 V and 1 mA.
_DIGITS = (1, 1, 3)
_FIELDS = ("power", "voltage", "current")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v)


class _Open:
    """The slot being filled: a sum and a count per field."""

    __slots__ = ("start", "sums", "counts")

    def __init__(self, start: int) -> None:
        self.start = start
        self.sums = [0.0, 0.0, 0.0]
        self.counts = [0, 0, 0]

    def add(self, values: tuple[float | None, ...]) -> None:
        for i, v in enumerate(values):
            if v is not None:
                self.sums[i] += v
                self.counts[i] += 1

    def row(self) -> list[Any]:
        return [
            self.start,
            *(
                round(self.sums[i] / self.counts[i], _DIGITS[i]) if self.counts[i] else None
                for i in range(3)
            ),
        ]

    def to_json(self) -> list[Any]:
        return [self.start, *self.sums, *self.counts]

    @classmethod
    def from_json(cls, raw: Any) -> _Open | None:
        if not isinstance(raw, list) or len(raw) != 7:
            return None
        if not all(_num(v) is not None for v in raw):
            return None
        acc = cls(int(raw[0]))
        acc.sums = [float(v) for v in raw[1:4]]
        acc.counts = [int(v) for v in raw[4:7]]
        return acc


class SocketHistory:
    """The 5-minute averages of each socket's power, voltage and current."""

    def __init__(self, retention: timedelta = timedelta(days=8)) -> None:
        self._retention_s = int(retention.total_seconds())
        self._max_rows = self._retention_s // _SLOT_S
        self._closed: dict[str, deque[list[Any]]] = {}
        self._open: dict[str, _Open] = {}
        self._dirty = False

    def add(
        self,
        sid: str,
        at: datetime,
        *,
        power_w: float | None,
        voltage_v: float | None = None,
        current_a: float | None = None,
    ) -> None:
        """Adds one sample. A sample before the open slot is ignored."""
        values = (power_w, voltage_v, current_a)
        if all(v is None for v in values):
            return
        start = int(at.timestamp()) // _SLOT_S * _SLOT_S
        acc = self._open.get(sid)
        if acc is not None and start < acc.start:
            return
        if acc is None or start > acc.start:
            if acc is not None:
                rows = self._closed.setdefault(sid, deque(maxlen=self._max_rows))
                rows.append(acc.row())
                self._dirty = True
            acc = self._open[sid] = _Open(start)
            self._prune(sid, start)
        acc.add(values)

    def _prune(self, sid: str, now_s: int) -> None:
        rows = self._closed.get(sid)
        cutoff = now_s - self._retention_s
        while rows and rows[0][0] <= cutoff:
            rows.popleft()

    def points(self, sid: str, from_dt: datetime, to_dt: datetime) -> list[dict[str, Any]]:
        """The slots that start in [from_dt, to_dt), oldest first. A field
        with no sample in a slot is left out of its point."""
        lo, hi = from_dt.timestamp(), to_dt.timestamp()
        rows = list(self._closed.get(sid) or ())
        acc = self._open.get(sid)
        if acc is not None:
            rows.append(acc.row())
        out = []
        for row in rows:
            if not lo <= row[0] < hi:
                continue
            point: dict[str, Any] = {"at": datetime.fromtimestamp(row[0], UTC)}
            for name, v in zip(_FIELDS, row[1:], strict=True):
                if v is not None:
                    point[name] = v
            out.append(point)
        return out

    def slot_count(self, sid: str) -> int:
        return len(self._closed.get(sid) or ()) + (1 if sid in self._open else 0)

    def forget_except(self, keep: set[str]) -> None:
        for sid in [s for s in {*self._closed, *self._open} if s not in keep]:
            self._closed.pop(sid, None)
            self._open.pop(sid, None)
            self._dirty = True

    def take_dirty(self) -> bool:
        """Whether a slot closed or a socket was forgotten since the last call."""
        dirty, self._dirty = self._dirty, False
        return dirty

    def to_json(self) -> dict[str, Any]:
        return {
            "sockets": {sid: list(rows) for sid, rows in self._closed.items()},
            "open": {sid: acc.to_json() for sid, acc in self._open.items()},
        }

    def load(self, data: Any) -> None:
        """Replaces the history with a stored one. Malformed rows are skipped."""
        self._closed, self._open = {}, {}
        if not isinstance(data, dict):
            return
        sockets = data.get("sockets")
        if isinstance(sockets, dict):
            for sid, raw_rows in sockets.items():
                if not isinstance(sid, str) or not isinstance(raw_rows, list):
                    continue
                rows: deque[list[Any]] = deque(maxlen=self._max_rows)
                for raw in raw_rows:
                    if (
                        isinstance(raw, list)
                        and len(raw) == 4
                        and _num(raw[0]) is not None
                        and all(v is None or _num(v) is not None for v in raw[1:])
                    ):
                        rows.append([int(raw[0]), *raw[1:]])
                self._closed[sid] = rows
        open_ = data.get("open")
        if isinstance(open_, dict):
            for sid, raw in open_.items():
                acc = _Open.from_json(raw)
                if isinstance(sid, str) and acc is not None:
                    self._open[sid] = acc
