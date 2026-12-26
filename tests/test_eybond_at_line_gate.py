"""One request at a time, also when a caller leaves the queue (D-3743)."""

import asyncio

from custom_components.svitgrid.eybond_at.line_gate import LineGate


async def _settle():
    await asyncio.sleep(0.25)


async def test_a_waiter_that_leaves_does_not_let_the_next_one_in():
    gate = LineGate(pause_s=0)
    end_first = await gate.acquire(lambda: 30)
    leaves = [asyncio.create_task(gate.acquire(lambda: 30)) for _ in range(2)]
    await asyncio.sleep(0)
    last = asyncio.create_task(gate.acquire(lambda: 30))
    await asyncio.sleep(0)
    for task in leaves:
        task.cancel()
    await _settle()
    assert not last.done(), "the first one is still on the wire"
    end_first()
    await _settle()
    assert last.done()


async def test_one_that_comes_after_it_left_waits_too():
    gate = LineGate(pause_s=0)
    end_first = await gate.acquire(lambda: 30)
    left = asyncio.create_task(gate.acquire(lambda: 30))
    await asyncio.sleep(0)
    left.cancel()
    await asyncio.sleep(0)
    last = asyncio.create_task(gate.acquire(lambda: 30))
    await _settle()
    assert not last.done()
    end_first()
    await _settle()
    assert last.done()


async def test_the_grace_of_the_holder_still_ends_the_wait():
    gate = LineGate(pause_s=0)
    await gate.acquire(lambda: 0.1)
    left = asyncio.create_task(gate.acquire(lambda: 30))
    await asyncio.sleep(0)
    left.cancel()
    await asyncio.wait_for(gate.acquire(lambda: 30), 1)
