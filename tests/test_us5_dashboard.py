"""US-5 單位達標儀表（README）。合成 fixture，不碰 data/ 與 training.db。

驗收條件：
  AC1 三類必修都 >= 4 小時才算達標（剛好 4 算達標）。
  AC2 依單位呈現達標率與各類缺口小時。
  AC3 有人簽到或院外核准後，儀表數字即時更新（下次載入即反映）。
  AC4 僅限承辦，其他身分 403。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402

TODAY = "2026-12-20"


def person(sid, unit, a, b, c):
    return {"id": sid, "name": f"測試員{sid}", "unit": unit,
            "done_hours": {"必修-病安": a, "必修-感控": b, "必修-法規": c}}


STAFF = [person("T01", "甲", 4, 4, 4),   # 剛好達標
         person("T02", "甲", 4, 4, 2),   # 法規缺 2
         person("T03", "乙", 4, 2, 4)]   # 感控缺 2
COURSES = [{"id": "C1", "title": "法規課", "category": "必修-法規", "date": TODAY,
            "start": "09:00", "end": "11:00", "capacity": 5}]
CLAIMS = [{"id": "X001", "staff": "T03", "category": "必修-感控", "title": "外訓", "date": "2026-06-01",
           "hours": 2, "cert_no": "CERT-A", "status": "待審"}]


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        (tmp / "data").mkdir()
        for name, rows in (("staff.json", STAFF), ("courses.json", COURSES), ("external_claims.json", CLAIMS)):
            (tmp / "data" / name).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.db = tmp / "t.db"
        appmod.init_db(self.db, tmp / "data")
        self.client = appmod.create_app(self.db).test_client()
        self.login(appmod.ADMIN)

    def tearDown(self):
        self._tmp.cleanup()

    def login(self, who):
        with self.client.session_transaction() as s:
            s["staff_id"] = who

    def units(self):
        """解析儀表板每單位的「全數達標」與「達標率」。"""
        html = self.client.get("/admin/dashboard").get_data(as_text=True)
        self.assertNotIn("403", html[:200])
        conn = appmod.connect(self.db)
        try:
            return {r["unit"]: r["met_all"] for r in conn.execute(
                "SELECT unit, SUM(id NOT IN (SELECT staff_id FROM gap WHERE gap > 0)) AS met_all "
                "FROM staff GROUP BY unit")}, html
        finally:
            conn.close()

    def test_met_requires_all_three(self):
        met, html = self.units()
        self.assertEqual(met, {"甲": 1, "乙": 0})
        self.assertIn("50%", html)   # 甲 1/2
        self.assertIn("0%", html)    # 乙 0/1

    def test_shows_gap_hours_per_unit(self):
        _, html = self.units()
        self.assertIn("缺 2 小時", html)
        self.assertIn("1 / 3", html)  # 全院

    def test_updates_after_checkin_and_approval(self):
        with mock.patch.object(appmod, "today", return_value=TODAY):
            conn = appmod.connect(self.db)
            conn.execute("INSERT INTO enrollment (staff_id, course_id, created_at) VALUES ('T02','C1','x')")
            conn.close()
            self.client.post("/admin/checkin/C1/T02")
        self.client.post("/admin/claims/X001", data={"decision": "核准"})
        met, html = self.units()
        self.assertEqual(met, {"甲": 2, "乙": 1})
        self.assertIn("3 / 3", html)
        self.assertIn("100%", html)

    def test_admin_only(self):
        self.login("T01")
        self.assertEqual(self.client.get("/admin/dashboard").status_code, 403)


if __name__ == "__main__":
    unittest.main()
