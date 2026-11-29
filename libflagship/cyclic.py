import unittest


class CyclicU16(int):
    """Cyclic 16-bit unsigned numbers, with special handling of wraparound

    When dealing with 16-bit counters, special care must be taken when
    overflowinging the number. For example, consider two increasing counter
    variables, x and y. At a point in time, we have:

        x == 0xFFF2
        y == 0xFFF5

    At this time `x < y` works, as expected. However, 12 steps later, we have:

        x == 0xFFFE
        y == 0x0001

    which will invert the result of `x < y`, even though the counters have
    increased at the same rate.

    Comparison therefore uses serial-number arithmetic (RFC 1982): `x < y`
    when y is ahead of x by less than half the number space (0x8000), so

       x, y = 0xFFFE, 0x0001

       (x < y) == False

    but:

       x, y = CyclicU16(0xFFFE), CyclicU16(0x0001)

       (x < y) == True

    The ordering is relative, so it holds wherever the wrap happens and for
    any distance below 0x8000 (an earlier fixed 0x100 window misordered
    counters more than 256 apart across the wrap). Counters compared here
    are never that far apart: the PPPP channels keep at most a few dozen
    packets in flight.
    """

    _HALF = 0x8000

    def __new__(cls, k):
        return int.__new__(cls, cls.trunc(k))

    @staticmethod
    def trunc(n):
        return int(n) & 0xFFFF

    def __hash__(self):
        return int(self)

    def __add__(self, k):
        return type(self)(int(self) + int(k))

    def __sub__(self, k):
        return type(self)(int(self) - int(k))

    def __eq__(self, k):
        return int(self) == self.trunc(k)

    def __ne__(self, k):
        return not self.__eq__(k)

    def __lt__(self, other):
        # other is ahead of self by less than half the space
        diff = self.trunc(int(other) - int(self))
        return 0 < diff < self._HALF

    def __gt__(self, other):
        # self is ahead of other by less than half the space
        diff = self.trunc(int(self) - int(other))
        return 0 < diff < self._HALF

    def __le__(self, other):
        return not self.__gt__(other)

    def __ge__(self, other):
        return not self.__lt__(other)


class TestCyclic(unittest.TestCase):

    def test_equal(self):
        C = CyclicU16

        self.assertEqual(C(0x42), 0x42)
        self.assertEqual(C(0x10001), 0x1)

    def test_lt(self):
        C = CyclicU16

        self.assertFalse(C(0x1) < C(0x1))
        self.assertFalse(C(0xFFFF) < C(0xFFFF))
        self.assertTrue(C(0x1) < C(0x2))
        self.assertFalse(C(0x2) < C(0x1))
        self.assertTrue(C(0x90) < C(0x120))
        self.assertFalse(C(0x120) < C(0x90))
        self.assertTrue(C(0x101) < C(0x120))
        self.assertFalse(C(0x120) < C(0x101))
        self.assertTrue(C(0xFFFE) < C(0xFFFF))
        self.assertTrue(C(0xFFFE) < C(0x10))
        self.assertTrue(C(0xFFFE) < C(0x110))
        self.assertTrue(C(0x7FFF) < C(0x8000))

    def test_gt(self):
        C = CyclicU16

        self.assertFalse(C(0x1) > C(0x1))
        self.assertFalse(C(0xFFFF) > C(0xFFFF))
        self.assertTrue(C(0x2) > C(0x1))
        self.assertFalse(C(0x1) > C(0x2))
        self.assertTrue(C(0x120) > C(0x90))
        self.assertFalse(C(0x90) > C(0x120))
        self.assertTrue(C(0x120) > C(0x101))
        self.assertFalse(C(0x101) > C(0x120))
        self.assertTrue(C(0xFFFF) > C(0xFFFE))
        self.assertTrue(C(0x10) > C(0xFFFE))
        self.assertTrue(C(0x110) > C(0xFFFE))
        self.assertTrue(C(0x8000) > C(0x7FFF))

    def test_overflow(self):
        C = CyclicU16

        n = C(0xFFFE)
        self.assertEqual(n, 0xFFFE)
        n += 1
        self.assertEqual(n, 0xFFFF)
        n += 1
        self.assertEqual(n, 0x0000)
        n += 1
        self.assertEqual(n, 0x0001)
