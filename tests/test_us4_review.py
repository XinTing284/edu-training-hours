"""US-4 院外研習審核（以 README 為準）。

驗收條件：
  AC1 時數 > 8、日期非 2026、證明編號重複、同仁不存在 → 拒絕核准，flash 顯示原因，status 維持「待審」。
  AC2 無上述問題 → 可核准，核准後時數計入個人學分（gap view）。
  AC3 有問題的申報仍可退件。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402

STAFF = [{"id": "T01", "name": "測試員01", "unit": "測試科",
          "done_hours": {"必修-病安": 0, "必修-感控": 0, "必修-法規": 0}},
         {"id": "T02", "name": "測試員02", "unit": "測試科",
          "done_hours": {"必修-病安": 0, "必修-感控": 0, "必修-法規": 0}}]


def claim(cid, staff="T01", date="2026-06-01", hours=3, cert=None):
    return {"id": cid, "staff": staff, "category": "必修-病安", "title": "外訓", "date": date,
            "hours": hours, "cert_no": cert or f"CERT-{cid}", "status": "待審"}


CLAIMS = [
    claim("OK"),
    claim("H9", hours=9),
    claim("H8", hours=8),                 # 邊界：剛好 8 小時可核准
    claim("Y25", date="2025-12-20"),
    claim("Y27", date="2027-01-02"),
    claim("D1", cert="CERT-DUP"),
    claim("D2", staff="T02", cert="CERT-DUP"),
    claim("NOBODY", staff="T99"),
]


class ReviewRulesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        data = tmp / "data"
        data.mkdir()
        for name, rows in (("staff.json", STAFF), ("courses.json", []), ("external_claims.json", CLAIMS)):
            (data / name).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.db = tmp / "t.db"
        appmod.init_db(self.db, data)
        self.client = appmod.create_app(self.db).test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def review(self, cid, decision):
        return self.client.post(f"/admin/claims/{cid}", data={"decision": decision}, follow_redirects=True)

    def status(self, cid):
        conn = appmod.connect(self.db)
        try:
            return conn.execute("SELECT status FROM claim WHERE id=?", (cid,)).fetchone()[0]
        finally:
            conn.close()

    def test_rejected_with_reason(self):
        cases = {"H9": "時數超過 8", "Y25": "日期非 2026 年", "Y27": "日期非 2026 年",
                 "D1": "證書號重複", "D2": "證書號重複", "NOBODY": "查無此員工"}
        for cid, reason in cases.items():
            with self.subTest(cid):
                html = self.review(cid, "通過").get_data(as_text=True)
                self.assertIn(f"{cid} 不能核准", html)
                self.assertIn(reason, html)
                self.assertEqual(self.status(cid), "待審")

    def test_approve_counts_toward_credit(self):
        for cid in ("OK", "H8"):
            self.review(cid, "通過")
            self.assertEqual(self.status(cid), "通過")
        conn = appmod.connect(self.db)
        try:
            earned = conn.execute("SELECT earned FROM gap WHERE staff_id='T01' AND category='必修-病安'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(earned, 11)

    def test_flagged_can_still_be_returned(self):
        self.review("H9", "退件")
        self.assertEqual(self.status("H9"), "退件")


if __name__ == "__main__":
    unittest.main()
