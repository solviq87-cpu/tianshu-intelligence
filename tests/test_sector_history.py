from datetime import date, timedelta
from hashlib import sha256
import struct
from unittest import TestCase
from unittest.mock import patch

from tianshu.history_market import sector_windows


class SectorWindows(TestCase):
    def test_exact_dates_identity_and_digest(self):
        days = [(date(2025,1,1)+timedelta(days=n)).isoformat() for n in range(103)]
        cfg = "样本|881001|12|1|0|X1".encode("gbk")
        raw = b"".join(struct.pack("<5I12x", int(d.replace("-", "")), 100, 300, 90, 100+n)
                       for n,d in enumerate(days))
        meta = dict(cfg=sha256(cfg).hexdigest(), series={
            "881001":["X1","样本","0"*64,sha256(raw).hexdigest()]})
        index = [dict(code="000001.SH", series=[[d,10] for d in days])]
        rows = [dict(industry="样本",industry_id="X1")]

        def read():
            with patch("tianshu.history_market.pinned", return_value=meta), \
                    patch("tianshu.history_market.private_read", side_effect=[cfg,raw]):
                return sector_windows(["index.json","pin"],index,rows)

        item, = read()
        self.assertEqual(item["series"][0][1],100)
        self.assertEqual(item["returns"]["1"],round(100/201,4))
        self.assertEqual(item["returns"]["60"],round(6000/142,4))
        rows[0]["industry"]="异名"
        self.assertEqual(read(),[])
        rows[0]["industry"]="样本"
        index[0]["series"][-1][0]="2025-12-31"
        self.assertEqual(read(),[])
        index[0]["series"][-1][0]=days[-1]
        raw=raw[:-1]+b"x"
        self.assertEqual(read(),[])
