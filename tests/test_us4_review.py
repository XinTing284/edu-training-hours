"""US-4 院外研習審核（以 README 為準）。

驗收條件：
  AC1 時數 > 8、日期非 2026、證明編號重複、同仁不存在 → 拒絕核准，flash 顯示原因，status 維持「待審」。
  AC2 無上述問題 → 可核准，核准後時數計入個人學分（gap view）。
  AC3 有問題的申報仍可退回。
  AC4 同仁可在 /me 申報，新增一筆「待審」（代碼接續 X###）；送出時只擋格式，業務規則留到核准時擋。
  AC5 審核頁與審核動作僅限承辦，其他身分 403。
  AC6 證書號先核准者勝：同號都待審時任一筆可核准；一筆核准後其他同號擋下並指出被誰核准；
      佔號那筆退回或改回待審後號碼釋出。DB 唯一索引保證同號最多一筆核准。
"""
import json
import sys
import tempfile
import unittest
from unittest import mock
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

    def login(self, who):
        with self.client.session_transaction() as s:
            s["staff_id"] = who

    def review(self, cid, decision):
        self.login(appmod.ADMIN)
        return self.client.post(f"/admin/claims/{cid}", data={"decision": decision}, follow_redirects=True)

    def status(self, cid):
        conn = appmod.connect(self.db)
        try:
            return conn.execute("SELECT status FROM claim WHERE id=?", (cid,)).fetchone()[0]
        finally:
            conn.close()

    def test_rejected_with_reason(self):
        cases = {"H9": "時數超過 8", "Y25": "日期非 2026 年", "Y27": "日期非 2026 年",
                 "NOBODY": "查無此員工"}
        for cid, reason in cases.items():
            with self.subTest(cid):
                html = self.review(cid, "核准").get_data(as_text=True)
                self.assertIn(f"{cid} 不能核准", html)
                self.assertIn(reason, html)
                self.assertEqual(self.status(cid), "待審")

    def test_approve_counts_toward_credit(self):
        for cid in ("OK", "H8"):
            self.review(cid, "核准")
            self.assertEqual(self.status(cid), "核准")
        conn = appmod.connect(self.db)
        try:
            earned = conn.execute("SELECT earned FROM gap WHERE staff_id='T01' AND category='必修-病安'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(earned, 11)

    def test_flagged_can_still_be_returned(self):
        self.review("H9", "退回")
        self.assertEqual(self.status("H9"), "退回")


    # ---------- AC6 證書號先核准者勝 ----------
    def test_duplicate_cert_first_approved_wins(self):
        self.review("D2", "核准")                       # 同號都待審 → 誰先都可以
        self.assertEqual(self.status("D2"), "核准")
        html = self.review("D1", "核准").get_data(as_text=True)
        self.assertIn("D1 不能核准", html)
        self.assertIn("已被 D2 核准", html)
        self.assertEqual(self.status("D1"), "待審")

    def test_released_cert_can_be_approved(self):
        for release in ("退回", "待審"):
            with self.subTest(release):
                self.review("D1", "待審")
                self.review("D2", "核准")
                self.review("D2", release)
                self.review("D1", "核准")
                self.assertEqual(self.status("D1"), "核准")

    def test_db_blocks_second_approval_race(self):
        """模擬檢查已通過、寫入前同號被搶先核准：DB 擋下，不 500、不留紀錄。"""
        self.review("D1", "核准")
        with mock.patch.object(appmod, "claim_flags", return_value={}):
            r = self.review("D2", "核准")
        self.assertEqual(r.status_code, 200)
        self.assertIn("D2 不能核准", r.get_data(as_text=True))
        self.assertEqual(self.status("D2"), "待審")
        conn = appmod.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit WHERE target='D2'").fetchone()[0], 0)
        finally:
            conn.close()

    # ---------- AC4 同仁申報 ----------
    def submit(self, **over):
        form = {"category": "必修-感控", "title": "院外感控研習", "date": "2026-11-02",
                "hours": "3", "cert_no": "CERT-NEW-1", **over}
        self.login("T02")
        return self.client.post("/me/claims", data=form, follow_redirects=True).get_data(as_text=True)

    def test_submit_creates_pending_claim(self):
        self.assertIn("已送出申報 X001", self.submit())
        self.assertIn("已送出申報 X002", self.submit(cert_no="CERT-NEW-2"))
        conn = appmod.connect(self.db)
        try:
            row = conn.execute("SELECT * FROM claim WHERE id='X001'").fetchone()
        finally:
            conn.close()
        self.assertEqual((row["staff_id"], row["status"], row["hours"]), ("T02", "待審", 3))

    def test_submit_rejects_bad_format(self):
        bad = {"category": "必修-不存在", "title": " ", "date": "2026/11/02",
               "hours": "abc", "cert_no": ""}
        for field, value in bad.items():
            with self.subTest(field):
                self.assertIn("申報失敗", self.submit(**{field: value}))
        for hours in ("0", "-1", "nan"):
            with self.subTest(hours=hours):
                self.assertIn("申報失敗", self.submit(hours=hours))

    def test_submitted_rule_breaker_blocked_at_approval(self):
        self.submit(hours="9")  # 送出不擋 → 核准時擋
        self.assertIn("時數超過 8", self.review("X001", "核准").get_data(as_text=True))
        self.assertEqual(self.status("X001"), "待審")

    def test_admin_cannot_submit(self):
        self.login(appmod.ADMIN)
        self.client.post("/me/claims", data={"category": "必修-感控"})
        conn = appmod.connect(self.db)
        try:
            self.assertIsNone(conn.execute("SELECT 1 FROM claim WHERE id='X001'").fetchone())
        finally:
            conn.close()

    # ---------- AC5 權限 ----------
    def test_review_requires_admin(self):
        self.login("T01")
        self.assertEqual(self.client.get("/admin/claims").status_code, 403)
        self.assertEqual(self.client.post("/admin/claims/OK", data={"decision": "核准"}).status_code, 403)
        self.assertEqual(self.status("OK"), "待審")


if __name__ == "__main__":
    unittest.main()
