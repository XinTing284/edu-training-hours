"""US-3 個人學分（README 決策紀錄 12-08 第 44–50 列）。用 data/ 題目包建暫存 DB，不碰 training.db。

驗收條件：
  AC1 只有「必修-病安／感控／法規」三類各自計算 4 小時缺口，選修不出現在缺口。
  AC2 某類 < 4 顯示「還差 X 小時」，≥ 4 顯示「已達標」（剛好 4 算達標）。
  AC3 時數一律顯示到小數點後 1 位（2.0 不顯示成 2）。
  AC4 選修不計入必修缺口，但計入「總完成時數」。
  AC5 時數 = done_hours + 已報名且已簽到的院內課 + 狀態「核准」的院外申報。
  AC6 只報名未簽到、待審、退回都不計入。
  AC7 只統計 2026 年度；2027 年的課可報名、可簽到，但不計入。
  AC8 「今天」是台灣時間（UTC+8）。

使用的題目包資料（setUp 會先驗證這些前提，資料改了要同步改測試）：
  U001 done_hours 病安 3、感控 2、法規 0，沒有院外申報 → 總完成時數 5.0
  U029 done_hours 病安 1、感控 3、法規 4；X006 選修-資訊 4h、X018 感控 6h、X019 法規 4h（三筆都可核准）
  U003 法規 5；X016 法規 4h，日期 2025-12-20
  K002 選修-資訊 2026-12-23 2h、K007 必修-病安 2026-12-24 2h、
  K010 必修-病安 2026-12-15 2h、K009 選修-資訊 2027-01-01 1h
"""
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402

REQUIRED = ["必修-感控", "必修-法規", "必修-病安"]  # gap view 依 category 排序


class CreditTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "t.db"
        appmod.init_db(self.db, appmod.DEFAULT_DATA)
        self.client = appmod.create_app(self.db).test_client()
        self.conn = appmod.connect(self.db)
        self._check_fixture()

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _check_fixture(self):
        q = lambda sql, *a: [tuple(r) for r in self.conn.execute(sql, a)]
        self.assertEqual(q("SELECT category, hours FROM base_hours WHERE staff_id='U001' ORDER BY category"),
                         [("必修-感控", 2), ("必修-法規", 0), ("必修-病安", 3)])
        self.assertEqual(q("SELECT id, category, date, hours FROM course WHERE id IN ('K002','K007','K009','K010')"
                           " ORDER BY id"),
                         [("K002", "選修-資訊", "2026-12-23", 2), ("K007", "必修-病安", "2026-12-24", 2),
                          ("K009", "選修-資訊", "2027-01-01", 1), ("K010", "必修-病安", "2026-12-15", 2)])
        self.assertEqual(q("SELECT id, staff_id, category, date, hours FROM claim"
                           " WHERE id IN ('X006','X016','X018','X019') ORDER BY id"),
                         [("X006", "U029", "選修-資訊", "2026-04-05", 4), ("X016", "U003", "必修-法規", "2025-12-20", 4),
                          ("X018", "U029", "必修-感控", "2026-05-16", 6), ("X019", "U029", "必修-法規", "2026-11-16", 4)])

    # ---------- helpers ----------
    def enroll(self, sid, cid, checked_in=False):
        """直接寫報名列：US-3 只測計算，不受 US-1 的「今天」規則影響。"""
        self.conn.execute("INSERT INTO enrollment VALUES (?,?,?,?)",
                          (sid, cid, appmod.now(), appmod.now() if checked_in else None))

    def review(self, cid, decision):
        with self.client.session_transaction() as s:
            s["staff_id"] = appmod.ADMIN  # README 決策：核准／退回僅限承辦
        r = self.client.post(f"/admin/claims/{cid}", data={"decision": decision}, follow_redirects=True)
        self.assertEqual(self.conn.execute("SELECT status FROM claim WHERE id=?", (cid,)).fetchone()[0], decision,
                         r.get_data(as_text=True)[-500:])

    def page(self, sid):
        with self.client.session_transaction() as s:
            s["staff_id"] = sid
        return self.client.get("/me").get_data(as_text=True)

    def card(self, html, category):
        """取出某類別卡片的純文字。"""
        for chunk in html.split('<div class="card">')[1:]:
            text = " ".join(re.sub(r"<[^>]+>", " ", chunk).split())
            if text.startswith(category):
                return text
        self.fail(f"頁面沒有 {category} 卡片")

    def total(self, html):
        m = re.search(r"總完成時數\s*([\d.]+)\s*小時", re.sub(r"<[^>]+>", " ", html))
        self.assertIsNotNone(m, "頁面沒有「總完成時數 X 小時」")
        return m.group(1)

    # ---------- AC ----------
    def test_ac1_only_required_have_gap(self):
        self.enroll("U001", "K002", checked_in=True)  # 有選修時數也不能長出選修缺口
        cats = [r[0] for r in self.conn.execute("SELECT category FROM gap WHERE staff_id='U001' ORDER BY category")]
        self.assertEqual(cats, REQUIRED)
        html = self.page("U001")
        self.assertNotIn('<div class="mute">選修-資訊</div>', html)

    def test_ac2_message(self):
        html = self.page("U001")
        self.assertIn("還差 1.0 小時", self.card(html, "必修-病安"))
        self.assertIn("還差 2.0 小時", self.card(html, "必修-感控"))
        self.assertIn("還差 4.0 小時", self.card(html, "必修-法規"))
        self.assertIn("已達標", self.card(self.page("U029"), "必修-法規"))  # 剛好 4 小時

    def test_ac3_one_decimal(self):
        html = self.page("U029")
        self.assertIn("已取得 4.0 / 需 4.0 小時", self.card(html, "必修-法規"))
        self.assertEqual(self.total(html), "8.0")

    def test_ac4_elective_in_total_not_gap(self):
        before = [tuple(r) for r in self.conn.execute("SELECT category, gap FROM gap WHERE staff_id='U001'")]
        self.assertEqual(self.total(self.page("U001")), "5.0")
        self.enroll("U001", "K002", checked_in=True)
        after = [tuple(r) for r in self.conn.execute("SELECT category, gap FROM gap WHERE staff_id='U001'")]
        self.assertEqual(before, after)
        self.assertEqual(self.total(self.page("U001")), "7.0")

    def test_ac5_checked_in_and_approved_count(self):
        self.enroll("U001", "K007", checked_in=True)
        html = self.page("U001")
        self.assertIn("已達標", self.card(html, "必修-病安"))  # 3 + 2
        self.assertEqual(self.total(html), "7.0")
        self.review("X018", "核准")
        html = self.page("U029")
        self.assertIn("已取得 9.0", self.card(html, "必修-感控"))  # 3 + 6
        self.assertEqual(self.total(html), "14.0")

    def test_ac6_excluded(self):
        self.enroll("U001", "K010")  # 報名未簽到
        html = self.page("U001")
        self.assertIn("還差 1.0 小時", self.card(html, "必修-病安"))
        self.assertEqual(self.total(html), "5.0")
        self.review("X019", "退回")  # X006 保持待審
        html = self.page("U029")
        self.assertIn("已取得 4.0", self.card(html, "必修-法規"))
        self.assertEqual(self.total(html), "8.0")

    def test_ac7_only_2026(self):
        appmod.enroll(self.conn, "U001", "K009")  # 2027 的課可以報名
        self.conn.execute("UPDATE enrollment SET checked_in_at=? WHERE staff_id='U001' AND course_id='K009'",
                          (appmod.now(),))  # 也可以簽到（簽到日規則屬 US-2，這裡直接寫入）
        self.assertEqual(self.total(self.page("U001")), "5.0")
        # 2025 年的申報就算繞過審核被改成核准，也不計入
        self.conn.execute("UPDATE claim SET status='核准' WHERE id='X016'")
        self.assertIn("已取得 5.0", self.card(self.page("U003"), "必修-法規"))

    def test_ac8_today_is_taiwan_time(self):
        tw = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        self.assertEqual(appmod.today(), tw)


if __name__ == "__main__":
    unittest.main()
