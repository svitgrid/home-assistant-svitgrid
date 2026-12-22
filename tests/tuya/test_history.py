"""A Tuya socket's local readings (svitgrid D-4127): 5-minute averages that
the app's detail chart reads over the LAN on an island."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.svitgrid.tuya.history import SLOT, SocketHistory

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def test_averages_the_samples_of_each_five_minute_slot():
    h = SocketHistory()
    h.add("sd1", T0, power_w=100.0, voltage_v=230.0, current_a=0.5)
    h.add("sd1", T0 + timedelta(minutes=2), power_w=200.0, voltage_v=232.0, current_a=1.0)
    h.add("sd1", T0 + timedelta(minutes=5), power_w=50.0, voltage_v=None, current_a=None)

    points = h.points("sd1", T0, T0 + timedelta(minutes=10))

    assert points == [
        {"at": T0, "power": 150.0, "voltage": 231.0, "current": 0.75},
        {"at": T0 + SLOT, "power": 50.0},
    ]


def test_a_slot_is_aligned_to_the_clock_and_the_window_is_half_open():
    h = SocketHistory()
    h.add("sd1", T0 + timedelta(minutes=3), power_w=10.0)
    h.add("sd1", T0 + timedelta(minutes=7), power_w=20.0)

    assert [p["at"] for p in h.points("sd1", T0, T0 + timedelta(minutes=10))] == [
        T0,
        T0 + SLOT,
    ]
    assert h.points("sd1", T0 + SLOT, T0 + timedelta(minutes=10)) == [
        {"at": T0 + SLOT, "power": 20.0}
    ]
    assert h.points("sd1", T0, T0 + SLOT) == [{"at": T0, "power": 10.0}]


def test_keeps_the_retention_and_drops_older_slots():
    h = SocketHistory(retention=timedelta(days=8))
    h.add("sd1", T0, power_w=1.0)
    h.add("sd1", T0 + timedelta(days=7, hours=23), power_w=2.0)
    assert len(h.points("sd1", T0 - SLOT, T0 + timedelta(days=9))) == 2

    h.add("sd1", T0 + timedelta(days=8, minutes=5), power_w=3.0)

    points = h.points("sd1", T0 - SLOT, T0 + timedelta(days=9))
    assert [p["power"] for p in points] == [2.0, 3.0]


def test_the_store_is_bounded_per_socket():
    h = SocketHistory(retention=timedelta(days=8))
    for i in range(3 * 288 * 8):
        h.add("sd1", T0 + i * SLOT, power_w=float(i))
    assert h.slot_count("sd1") <= 8 * 288 + 1


def test_a_sample_older_than_the_open_slot_is_ignored():
    h = SocketHistory()
    h.add("sd1", T0 + SLOT, power_w=10.0)
    h.add("sd1", T0, power_w=99.0)
    assert h.points("sd1", T0, T0 + 2 * SLOT) == [{"at": T0 + SLOT, "power": 10.0}]


def test_round_trips_through_its_stored_form_and_forgets_removed_sockets():
    h = SocketHistory()
    h.add("sd1", T0, power_w=100.0, voltage_v=230.0, current_a=0.5)
    h.add("sd1", T0 + SLOT, power_w=10.0)
    h.add("sd2", T0, power_w=5.0)

    again = SocketHistory()
    again.load(h.to_json())

    assert again.points("sd1", T0, T0 + 2 * SLOT) == h.points("sd1", T0, T0 + 2 * SLOT)
    again.forget_except({"sd1"})
    assert again.points("sd2", T0, T0 + SLOT) == []


def test_load_skips_malformed_rows():
    h = SocketHistory()
    h.load({"sockets": {"sd1": [[1, 2], "x", [int(T0.timestamp()), 10.0, None, None]]}})
    assert h.points("sd1", T0, T0 + SLOT) == [{"at": T0, "power": 10.0}]
    h.load({"sockets": "nope"})
    assert h.points("sd1", T0, T0 + SLOT) == []


def test_reports_when_a_slot_closed_since_the_last_save():
    h = SocketHistory()
    h.add("sd1", T0, power_w=1.0)
    assert h.take_dirty() is False
    h.add("sd1", T0 + SLOT, power_w=1.0)
    assert h.take_dirty() is True
    assert h.take_dirty() is False
