"""The second solar input of an Anern EVO-8200 and EVO-10200 (svitgrid D-3743).

`QPIGS` has input 1 alone. Input 2 is in Modbus registers 4563 (volts x 10) and
4564 (watts), which the inverter answers on the same line. The phone and the ED
board follow the same rules, and all three replay `anern_input_2.json`.
"""

from __future__ import annotations

from typing import NamedTuple

from .modbus_rtu import build_read, crc16

# The exact stored model ids. Another model may stop answering after Modbus.
MODELS = frozenset({"anern_evo_8200", "anern_evo_10200"})
_ALWAYS_HAS_IT = "anern_evo_10200"

REQUEST = build_read(slave=5, address=4563, count=2)

# Why a reading has no input 2: the stick takes only text, a lost answer, or
# 0 V and 0 W from an input that never had sun. The app reads these words.
MISSING_FIELD = "pvInput2Missing"
NOT_ASKED, NO_ANSWER, ZEROS = MISSING = ("not_asked", "no_answer", "zeros")

# Below this an input has no sun: it floats at 40 to 54 V at night.
SUN_V = 90.0
# Above these a frame is damaged, or has its bytes in the wrong order.
_MAX_V, _MAX_W = 500.0, 6000

_HOLD_S = 120.0
# How late a poll may come and still be the next one.
_POLL_GRACE_S = 60.0
_SOON_S, _LATER_S = 300.0, 3600.0


class Value(NamedTuple):
    volts: float
    watts: float


def decode(reply: bytes) -> Value | None:
    """None for what is no whole answer to `REQUEST`, or no possible value.

    The two bytes of each data word are swapped, unlike in the registers that
    hold settings.
    """
    if len(reply) != 9 or reply[:3] != b"\x05\x03\x04":
        return None
    if int.from_bytes(reply[7:], "little") != crc16(reply[:7]):
        return None
    volts = int.from_bytes(reply[3:5], "little") / 10
    watts = int.from_bytes(reply[5:7], "little")
    return Value(volts, watts) if volts <= _MAX_V and watts <= _MAX_W else None


class SolarInput2:
    """What input 2 of one inverter gives, from poll to poll.

    It outlives the connections of the stick. Every `now` is in seconds of one
    monotonic clock.

    An inverter with one input answers zeros, an exception or nothing. It is
    asked again after 5 minutes, and then hourly. An EVO-10200 always has input
    2, so there it stays 5 minutes.

    After the input has once had sun, a lost answer keeps the last value, so
    that it does not cut the solar power in half. The value stays for 2 minutes,
    or until one more poll could have come, whichever is longer. The reading
    then has input 1 alone, without `pvVoltage2`. Such an input posts its
    voltage at night too, so the missing voltage says that nobody read it.
    """

    def __init__(self, model_id: str) -> None:
        self._always = model_id == _ALWAYS_HAS_IT
        # Between two regular polls. The loop sets it before each of them.
        self.interval_s = 0.0
        self._confirmed = False
        self._misses = 0
        self._ask_at: float | None = None
        self._answered_at = 0.0
        self._hold_s = _HOLD_S
        self._last: Value | None = None
        self._missing: str | None = None
        # What the last question gave, its text, and the state logged last.
        self._state: str | None = None
        self._text = ""
        self._said: str | None = None

    def is_due(self, now: float) -> bool:
        return self._ask_at is None or now >= self._ask_at

    def note(self, reply: bytes | None, now: float) -> None:
        """What came back at `now`. None for silence."""
        answer = decode(reply) if reply else None
        sun = answer is not None and answer.volts >= SUN_V
        self._confirmed = self._confirmed or sun
        if answer is not None and (self._confirmed or any(answer)):
            self._misses = 0
            self._ask_at = None
            self._answered_at = now
            # The next regular poll comes after the interval of today, also
            # when the interval changes meanwhile.
            self._hold_s = max(_HOLD_S, self.interval_s + _POLL_GRACE_S)
            self._last = Value(answer.volts if self._confirmed else 0, answer.watts if sun else 0)
            self._missing = None
            self._see(reply, answer, None)
            return
        self._misses += 1
        # After zeros a lost answer changes nothing: the question gets through.
        if answer is not None:
            self._missing = ZEROS
        elif self._missing != ZEROS:
            self._missing = NO_ANSWER
        wait = _SOON_S if self._confirmed or self._always or self._misses == 1 else _LATER_S
        if self._confirmed and now - self._answered_at < self._hold_s:
            wait = None
        self._ask_at = None if wait is None else now + wait
        self._see(reply, answer, wait)

    def not_asked(self) -> None:
        """The poll was due and could not ask: a stick that takes only text."""
        self._missing = NOT_ASKED
        self._state = self._text = "not asked: this stick takes only text"

    def _see(self, reply: bytes | None, answer: Value | None, wait: float | None) -> None:
        raw = (reply or b"")[:9].hex()
        if answer is None:
            state, text = ("no value", f"no value in {raw}") if raw else ("no answer",) * 2
        elif answer.volts >= SUN_V:
            state, text = "sun", f"{answer.volts:.1f} V, {answer.watts} W ({raw})"
        else:
            state, text = "no sun", f"{answer.volts:.1f} V, no sun ({raw})"
        again = "" if wait is None else f"; asked again in {wait / 60:.0f} min"
        self._state, self._text = state + again, text + again

    def news(self) -> str | None:
        """The text for the log, once per change of the state."""
        if self._state == self._said:
            return None
        self._said = self._state
        return self._text

    def value_at(self, now: float) -> Value | None:
        """What to post. None: input 1 alone."""
        return self._last if now - self._answered_at <= self._hold_s else None

    def missing_at(self, now: float) -> str | None:
        """One of `MISSING` when there is nothing to post, if it is known."""
        return self._missing if self.value_at(now) is None else None
