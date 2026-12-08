"""CyclicU16 wraparound ordering and Channel/Wire cross-thread state."""

import threading

import pytest

from libflagship.cyclic import CyclicU16 as C
from libflagship.ppppapi import Channel, Wire


@pytest.mark.parametrize(
    "older,newer",
    [
        (0xFFF0, 0x0100),  # 0x110 apart across the wrap (old window was 0x100)
        (0xFFFE, 0x0110),
        (0xF000, 0x0F00),
        (0x7FFF, 0x8000),  # the case a 0x8000 "wrap" setting breaks
        (0x0001, 0x0002),
        (0x0090, 0x0120),
        (0xFFFE, 0x0010),
        (0x8000, 0xFFFF),
    ],
)
def test_ordering_is_modular_within_half_the_space(older, newer):
    assert C(older) < C(newer)
    assert C(newer) > C(older)
    assert not C(newer) < C(older)
    assert not C(older) > C(newer)
    assert C(older) <= C(newer) and C(newer) >= C(older)


def test_equal_values_are_neither_less_nor_greater():
    for v in (0, 0x7FFF, 0x8000, 0xFFFF):
        assert not C(v) < C(v) and not C(v) > C(v)
        assert C(v) <= C(v) and C(v) >= C(v)


def test_rx_drw_accepts_new_packets_after_a_long_gap_across_the_wrap():
    chan = Channel(0)
    chan.rx_ctr = C(0xFFF0)
    chan.rx_drw(0x0100, b"new")
    assert 0x0100 in chan.rxqueue, "a newer packet was discarded as old"


def test_rx_drw_still_drops_duplicates_across_the_wrap():
    chan = Channel(0)
    chan.rx_ctr = C(0x0010)
    chan.rx_drw(0xFFF0, b"old")
    assert chan.rxqueue == {}


def _blocked_while_held(lock, fn):
    """True if fn() cannot complete while `lock` is held by this thread."""
    done = threading.Event()

    def target():
        fn()
        done.set()

    with lock:
        t = threading.Thread(target=target, daemon=True)
        t.start()
        blocked = not done.wait(0.2)
    t.join(2.0)
    return blocked and done.is_set()


def test_rx_ack_and_poll_take_the_tx_lock_used_by_reset_tx():
    chan = Channel(0)
    assert _blocked_while_held(chan._tx_lock, lambda: chan.rx_ack({0}))
    assert _blocked_while_held(chan._tx_lock, chan.poll)


def test_wire_clear_waits_for_the_condition():
    wire = Wire()
    wire.write(b"partial")
    assert _blocked_while_held(wire._cond, wire.clear)
    assert bytes(wire.buf) == b""


def test_wire_resync_drops_bytes_before_the_next_marker():
    wire = Wire()
    wire.write(b"XZYHjunkXZYHrest")
    assert wire.resync(b"XZYH") is True
    assert bytes(wire.buf) == b"XZYHrest"


def test_wire_resync_keeps_a_possible_partial_marker():
    wire = Wire()
    wire.write(b"garbageXZ")
    assert wire.resync(b"XZYH") is False
    assert bytes(wire.buf) == b"eXZ"
