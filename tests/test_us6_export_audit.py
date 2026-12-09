"""US-6 未達標名單匯出與異動紀錄（README）。合成 fixture，不碰 data/ 與 training.db。

驗收條件：
  AC1 承辦按匯出 → 下載全院未達標名單 CSV，UTF-8 含 BOM。
  AC2 每類必修缺口各一欄；達標者不出現；該類無缺口填 0。
  AC3 簽到、撤銷簽到、核准、退回、改回待審都寫一筆異動紀錄（時間、身分、動作、對象）。
  AC4 被規則擋下或沒改到資料的動作不寫紀錄。
  AC5 匯出與異動紀錄頁僅限承辦，其他身分 403。
"""
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402

TODAY = "2026-12-20"


def person(sid, a, b, c):
    return {"id": sid, "name": f"測試員{sid}", "unit": "甲",
            "done_hours": {"必修-病安": a, "必修-感控": b, "必修-法規": c}}


STAFF = [person("T01", 4, 4, 4), person("T02", 1, 4, 2.5)]
COURSES = [{"id": "C1", "title": "課", "category": "必修-病安", "date": TODAY,
            "start": "09:00", "end": "10:00", "capacity": 5}]


def claim(cid, hours=2):
    return {"id": cid, "staff": "T02", "category": "必修-法規", "title": "外訓", "date": "2026-06-01",
            "hours": hours, "cert_no": f"CERT-{cid}", "status": "待審"}


CLAIMS = [claim("X001"), claim("X002"), claim("X003", hours=12)]


class ExportAuditTest(unittest.TestCase):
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

    def audit(self):
        conn = appmod.connect(self.db)
        try:
            return [tuple(r) for r in conn.execute("SELECT actor, action, target FROM audit ORDER BY id")]
        finally:
            conn.close()

    # ---------- AC1、AC2 ----------
    def test_export_csv_with_bom_and_gap_columns(self):
        r = self.client.get("/admin/export/unmet.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        raw = r.get_data()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(rows[0].keys() >= {"員工編號", "單位", "必修-病安缺口", "必修-感控缺口", "必修-法規缺口"}, True)
        self.assertEqual([x["員工編號"] for x in rows], ["T02"])   # T01 達標不出現
        self.assertEqual((float(rows[0]["必修-病安缺口"]), float(rows[0]["必修-感控缺口"]),
                          float(rows[0]["必修-法規缺口"])), (3, 0, 1.5))

    # ---------- AC3 ----------
    def test_checkin_and_review_are_logged(self):
        conn = appmod.connect(self.db)
        conn.execute("INSERT INTO enrollment (staff_id, course_id, created_at) VALUES ('T02','C1','x')")
        conn.close()
        with mock.patch.object(appmod, "today", return_value=TODAY):
            self.client.post("/admin/checkin/C1/T02")
            self.client.post("/admin/checkin/C1/T02", data={"undo": "1"})
        self.client.post("/admin/claims/X001", data={"decision": "核准"})
        self.client.post("/admin/claims/X002", data={"decision": "退回"})
        self.client.post("/admin/claims/X002", data={"decision": "待審"})
        A = appmod.ADMIN
        self.assertEqual(self.audit(), [(A, "簽到", "C1/T02"), (A, "撤銷簽到", "C1/T02"),
                                        (A, "核准", "X001"), (A, "退回", "X002"), (A, "待審", "X002")])
        conn = appmod.connect(self.db)
        ts = conn.execute("SELECT ts FROM audit LIMIT 1").fetchone()[0]
        conn.close()
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
        html = self.client.get("/admin/audit").get_data(as_text=True)
        self.assertIn("撤銷簽到", html)
        self.assertIn("X002", html)

    # ---------- AC4 ----------
    def test_blocked_actions_not_logged(self):
        self.client.post("/admin/claims/X003", data={"decision": "核准"})       # 時數 12 被擋
        with mock.patch.object(appmod, "today", return_value=TODAY):
            self.client.post("/admin/checkin/C1/T01")                           # 未報名
        self.assertEqual(self.audit(), [])

    # ---------- AC5 ----------
    def test_admin_only(self):
        self.login("T02")
        for url in ("/admin/export/unmet.csv", "/admin/audit"):
            with self.subTest(url):
                self.assertEqual(self.client.get(url).status_code, 403)


if __name__ == "__main__":
    unittest.main()
