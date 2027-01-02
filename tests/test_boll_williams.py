"""Fabricated prices only. Independent recurrences for the formula boundary tests."""
from statistics import mean, stdev
from unittest import TestCase

from tianshu.boll_williams import NAMES, _bar, _series, _signals
from tianshu.history_technical import extra


def prices(count, phase=0):
    offsets = [0]*6 + [-300, 250, 0, 0]
    return [10000 + i*5 + offsets[(i+phase) % 10] for i in range(count)]


def bars(closes):
    return [_bar(p, p+20, p-20, 1000) for p in closes]


def ema(xs, n):
    result = [mean(xs[:n])]
    for x in xs[n:]:
        result.append((2*x+(n-1)*result[-1])/(n+1))
    return result


class FormulaTests(TestCase):
    def test_reference_math_and_existing_technicals(self):
        c = prices(99)
        data = bars(c)
        states = list(_series(data))
        for n in (35, 60, 61, 98, 99):
            x, close = states[n-1], c[n-1]
            mid, sd = mean(c[n-20:n]), stdev(c[n-20:n])
            upper, lower = mid+2*sd, mid-2*sd
            fast, slow = ema(c[:n], 12), ema(c[:n], 26)
            dif = [a-b for a, b in zip(fast[14:], slow)]
            signal = ema(dif, 9)[-1]
            wrs = []
            for i in range(n-2, n+1):
                high, low = max(c[i-14:i])+20, min(c[i-14:i])-20
                wrs.append((high-c[i-1])/(high-low))
            for k, expected in dict(mid=mid, sd=sd, upper=upper, lower=lower,
                                    pb=(close-lower)/(upper-lower), bw=0.6*(upper-lower)/mid,
                                    dif=dif[-1], dea=signal, hist=2*(dif[-1]-signal),
                                    wr=wrs[-1], wrma=mean(wrs)).items():
                self.assertAlmostEqual(x[k], expected, places=9, msg=k)
            legacy = extra([(p,p+20,p-20,p,1000) for p in c[:n]])
            self.assertAlmostEqual(x["wr"], -legacy["TA_WILLR"]/100)
            self.assertEqual(x["obv"], legacy["TA_OBV"])
            self.assertEqual(x["obv_ma30"], mean(t["obv"] for t in states[n-30:n]))

    def test_first_full_windows_and_prefix_invariance(self):
        data = bars(prices(103))
        states = list(_series(data))
        for field, n in dict(wr=14, wrma=16, pb=20, bw=20, exits=21, dif=26, obv_ma30=30,
                             dea=34, hist=34, ma60=60).items():
            self.assertIsNone(states[n-2][field], field)
            self.assertIsNotNone(states[n-1][field], field)
        for name, n in zip(NAMES, [35,61,35,35]):
            self.assertIsNone(states[n-2]["entries"][name])
            self.assertIsNotNone(states[n-1]["entries"][name])
        for n in (20, 34, 35, 60, 61, 98):
            self.assertEqual(states[:n], list(_series(data[:n])))
        self.assertEqual(states, list(_series(data + [_bar(1, 1, 1, 1)]))[:-1])

    def test_sample_std_zero_width_and_missing_williams(self):
        flat = [_bar("10.01", "10.01", "10.01", 50)]*65
        x, y = list(_series(flat+[_bar(11,11,11,50)]))[-2:]
        self.assertEqual((x["sd"], x["bw"]), (0.,0.))
        for field in ("pb", "wr", "wrma", "exits"):
            self.assertIsNone(x[field])
        self.assertIsNotNone(y["pb"])
        self.assertEqual(y["entries"], dict.fromkeys(NAMES))
        self.assertIsNone(y["exits"])
        # Missing H/L on an otherwise valid day must not poison close-only variants.
        c = prices(98)
        data = bars(c)
        data[-1] = _bar(c[-1], volume=500)
        self.assertEqual(list(list(_series(data))[-1]["entries"].values()), [True, True, None, True])
        for invalid in ((0,), (-1,), ("NaN",), (10, 9, 8), (10, 11, 12), (10, 11, 9, 0),
                        (10, 11, 9, "1.5"), (True,)):
            with self.assertRaises(ValueError):
                _bar(*invalid)

    def test_60_is_not_90_and_latest_does_not_require_60(self):
        for changes, expected in (({7:11000}, [True,True,True,True]),
                                  ({37:11000}, [True,False,True,True]),
                                  ({77:10735}, [True,True,False,True]),
                                  ({94:10500,95:10490}, [False,False,False,True])):
            c = prices(98)
            for i, price in changes.items():
                c[i] = price
            x = list(_series(bars(c)))[-1]
            self.assertEqual(list(x["entries"].values()), expected)
            self.assertEqual(x["checks"]["ma60_up"], mean(c[-60:]) > mean(c[-61:-1]))
            if 7 in changes or 37 in changes:
                self.assertNotEqual(x["checks"]["ma60_up"], mean(c[-90:]) > mean(c[-91:-1]))

    def test_ties_crossings_and_independent_swing_arms(self):
        prev = dict(pb=0, bw=0, hist=1, wrma=0.9)
        today = dict(pb=0.6, bw=0.5, hist=1, dif=2, dea=1, wrma=0.7,
                     above60=True, above20=True, obv_above=None)
        def check(**changes):
            return list(_signals(today | changes, prev, False, True, True)["entries"].values())
        self.assertEqual(check(), [True, True, True, False])
        self.assertFalse(check(pb=0.5)[0])
        self.assertFalse(check(hist=0.9)[0])
        self.assertFalse(check(wrma=0.8)[2])
        self.assertFalse(check(hist=2, dif=1)[3])
        self.assertTrue(check(hist=2)[3])
        prev.update(pb=0.5, bw=0.5, wrma=0.7)
        self.assertFalse(check()[2])
        self.assertIsNone(check(hist=2)[3])
        self.assertTrue(check(hist=2, obv_above=True)[3])
        self.assertFalse(check(hist=2, obv_above=False)[3])
        for old, current, expected in ((1,0.49,[1,0.5]), (1.2,1,[]), (0.5,0.4,[0.5]), (1.1,0.5,[1])):
            result = _signals(today | dict(pb=current), prev | dict(pb=old), False, True, True)
            self.assertEqual(result["exits"], expected)

    def test_obv_restarts_after_missing_volume(self):
        c = prices(98)
        c[96] = 10310
        data = bars(c)
        self.assertTrue(list(_series(data))[-1]["entries"][NAMES[3]])
        data[-30] = _bar(c[-30], c[-30]+20, c[-30]-20)
        last = list(_series(data+[_bar(c[-1], volume=777)]))
        self.assertIsNone(last[-2]["entries"][NAMES[3]])
        self.assertIsNone(last[-2]["obv_ma30"])
        self.assertEqual(last[-1]["obv"], last[-2]["obv"])
        self.assertIsNotNone(last[-1]["obv_ma30"])
