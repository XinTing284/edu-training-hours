"""US-1 課程列表與報名：顯示名額；同日時段交集或額滿時拒絕報名。

驗收條件：
  AC1 課程列表顯示每堂課的 已報名/名額。
  AC2 同日且 StartA < EndB 且 EndA > StartB → 拒絕，訊息含「時段衝突」。
  AC3 已報名人數 >= 名額 → 拒絕，訊息含「名額已滿」；額滿課程按鈕為停用。
  AC4 邊界：首尾相接（EndA == StartB）、不同日期、同時段但他人報名 → 允許。
  AC5 多人同時搶最後一個名額，只有一人成功（不超賣）。
  AC6 同仁可在課程列表和個人頁取消報名，取消後剩餘名額立即 +1，別人馬上就能報。
  AC7 課程日期是今天或之後才可報名；過期的課拒絕，訊息為「課程已結束，不可報名」。
"""
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402

STAFF = [{"id": f"T{i:02d}", "name": f"測試員{i:02d}", "unit": "測試科",
          "done_hours": {"必修-病安": 0, "必修-感控": 0, "必修-法規": 0}} for i in range(1, 8)]
COURSES = [
    {"id": "C1", "title": "早上課", "category": "必修-病安", "date": "2027-01-05", "start": "09:00", "end": "10:00", "capacity": 10},
    {"id": "C2", "title": "重疊課", "category": "必修-感控", "date": "2027-01-05", "start": "09:30", "end": "11:00", "capacity": 10},
    {"id": "C3", "title": "接續課", "category": "必修-法規", "date": "2027-01-05", "start": "10:00", "end": "11:00", "capacity": 10},
    {"id": "C4", "title": "隔天同時段", "category": "必修-病安", "date": "2027-01-06", "start": "09:00", "end": "10:00", "capacity": 10},
    {"id": "C5", "title": "小班", "category": "選修-資訊", "date": "2027-01-07", "start": "13:00", "end": "14:00", "capacity": 1},
    {"id": "C6", "title": "包住整段", "category": "選修-臨床", "date": "2027-01-05", "start": "08:00", "end": "12:00", "capacity": 10},
]


def make_fixture(tmp: Path) -> Path:
    data = tmp / "data"
    data.mkdir()
    for name, rows in (("staff.json", STAFF), ("courses.json", COURSES), ("external_claims.json", [])):
        (data / name).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    db = tmp / "t.db"
    appmod.init_db(db, data)
    return db


class EnrollRulesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = make_fixture(Path(self._tmp.name))
        self.conn = appmod.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def assertRejected(self, staff, course, needle):
        with self.assertRaises(appmod.EnrollError) as cm:
            appmod.enroll(self.conn, staff, course)
        self.assertIn(needle, str(cm.exception))

    def count(self, course):
        return self.conn.execute("SELECT COUNT(*) FROM enrollment WHERE course_id=?", (course,)).fetchone()[0]

    # AC2
    def test_overlap_rejected(self):
        appmod.enroll(self.conn, "T01", "C1")
        self.assertRejected("T01", "C2", "時段衝突")      # 09:30 < 10:00 且 11:00 > 09:00
        self.assertEqual(self.count("C2"), 0)

    def test_containing_interval_rejected(self):
        appmod.enroll(self.conn, "T01", "C1")
        self.assertRejected("T01", "C6", "時段衝突")      # 08:00–12:00 包住 09:00–10:00

    # AC4
    def test_back_to_back_allowed(self):
        appmod.enroll(self.conn, "T01", "C1")
        appmod.enroll(self.conn, "T01", "C3")             # EndA == StartB 不算交集

    def test_other_day_same_time_allowed(self):
        appmod.enroll(self.conn, "T01", "C1")
        appmod.enroll(self.conn, "T01", "C4")

    def test_conflict_is_per_person(self):
        appmod.enroll(self.conn, "T01", "C1")
        appmod.enroll(self.conn, "T02", "C2")

    def test_duplicate_rejected(self):
        appmod.enroll(self.conn, "T01", "C1")
        self.assertRejected("T01", "C1", "已報名")

    # AC3
    def test_full_rejected(self):
        appmod.enroll(self.conn, "T01", "C5")
        self.assertRejected("T02", "C5", "名額已滿")
        self.assertEqual(self.count("C5"), 1)

    # AC5
    def test_last_seat_race_no_oversell(self):
        results, barrier = [], threading.Barrier(6)

        def grab(sid):
            conn = appmod.connect(self.db)
            barrier.wait()
            try:
                appmod.enroll(conn, sid, "C5")
                results.append("ok")
            except appmod.EnrollError:
                results.append("rejected")
            except Exception as e:  # 鎖衝突等非預期錯誤：使用者會看到 500，不算合格的拒絕
                results.append(repr(e))
            finally:
                conn.close()

        threads = [threading.Thread(target=grab, args=(f"T{i:02d}",)) for i in range(2, 8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["ok"] + ["rejected"] * 5, results)
        self.assertEqual(self.count("C5"), 1)

    # AC7
    def test_past_course_rejected(self):
        with mock.patch.object(appmod, "today", return_value="2027-01-06"):
            self.assertRejected("T01", "C1", "課程已結束，不可報名")   # 2027-01-05 已過
            appmod.enroll(self.conn, "T01", "C4")                       # 當天 → 允許
            appmod.enroll(self.conn, "T01", "C5")                       # 之後 → 允許
        self.assertEqual(self.count("C1"), 0)


class EnrollWebTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db = make_fixture(Path(self._tmp.name))
        self.client = appmod.create_app(db).test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def login(self, sid):
        self.client.post("/whoami", data={"staff_id": sid})

    def page(self):
        return self.client.get("/courses").get_data(as_text=True)

    # AC1
    def test_list_shows_capacity(self):
        html = self.page()
        self.assertIn("0/10", html)
        self.assertIn("0/1", html)

    def test_enroll_updates_count(self):
        self.login("T01")
        r = self.client.post("/courses/C1/enroll", follow_redirects=True)
        html = r.get_data(as_text=True)
        self.assertIn("報名成功", html)
        self.assertIn("1/10", html)

    # AC2 + AC3 through the web layer
    def test_web_rejects_overlap_and_full(self):
        self.login("T01")
        self.client.post("/courses/C1/enroll")
        html = self.client.post("/courses/C2/enroll", follow_redirects=True).get_data(as_text=True)
        self.assertIn("時段衝突", html)
        self.client.post("/courses/C5/enroll")
        self.login("T02")
        html = self.client.post("/courses/C5/enroll", follow_redirects=True).get_data(as_text=True)
        self.assertIn("名額已滿", html)
        self.assertIn("額滿", html)                      # 按鈕顯示額滿且 disabled

    # AC3：額滿課程的按鈕停用
    def test_full_course_button_disabled(self):
        self.login("T01")
        self.client.post("/courses/C5/enroll")
        self.login("T02")
        self.assertRegex(self.page(), r"<button\s+disabled\s*>\s*額滿\s*</button>")

    # AC6：課程列表、個人頁都能取消；額滿課取消後名額 +1，別人立刻能報
    def test_cancel_frees_seat(self):
        for src in ("/courses", "/me"):
            with self.subTest(src=src):
                self.login("T01")
                self.client.post("/courses/C5/enroll")
                self.assertIn("1/1", self.page())
                html = self.client.post("/courses/C5/cancel", headers={"Referer": src},
                                        follow_redirects=True).get_data(as_text=True)
                self.assertIn("已取消報名", html)
                self.assertIn("0/1", self.page())
                self.login("T02")
                html = self.client.post("/courses/C5/enroll", follow_redirects=True).get_data(as_text=True)
                self.assertIn("報名成功", html)
                self.client.post("/courses/C5/cancel")       # 還原給下一輪

    def test_cancel_button_on_list_and_me(self):
        self.login("T01")
        self.client.post("/courses/C1/enroll")
        cancel = r'action="/courses/C1/cancel"[^>]*>(?:(?!</form>).)*<button'  # 表單內要有按鈕，不能只有 action
        self.assertRegex(self.page(), f"(?s){cancel}")
        self.assertRegex(self.client.get("/me").get_data(as_text=True), f"(?s){cancel}")

    # AC7 through the web layer
    def test_web_rejects_past_course(self):
        self.login("T01")
        with mock.patch.object(appmod, "today", return_value="2027-01-06"):
            html = self.client.post("/courses/C1/enroll", follow_redirects=True).get_data(as_text=True)
        self.assertIn("課程已結束，不可報名", html)

    def test_enroll_requires_identity(self):
        html = self.client.post("/courses/C1/enroll", follow_redirects=True).get_data(as_text=True)
        self.assertIn("請先在右上角選擇您的身分", html)


if __name__ == "__main__":
    unittest.main()
