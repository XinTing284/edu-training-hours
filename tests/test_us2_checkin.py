"""US-2 簽到：只有承辦能簽到；未報名拒絕；僅限課程當天；已簽到不重複計。

驗收條件（README US-2 + 決策紀錄 12-08）：
  AC1 未報名（含已取消報名、查無員工／課程）→ 拒絕，訊息含「未報名」，不產生簽到紀錄。
  AC2 重複簽到 → 時數只算一次、保留第一次簽到時間，訊息含「已簽到過」。
  AC3 僅限課程當天簽到；前一天、後一天 → 拒絕，訊息含「僅限課程當天」。
  AC4 只有「承辦」身分能開簽到頁、能簽到；同仁或未選身分 → 403。
  AC5 身分下拉選單有「承辦」選項（/whoami staff_id=承辦）。
  AC6 簽到後時數計入該類別；選修不影響三類必修缺口。
  AC7 已簽到者不能自行取消報名；承辦撤銷簽到後時數扣回、可再簽。
  AC8 簽到名單只列該課報名者，並顯示 已簽到/報名 人數。

今天固定為 2026-12-20（mock `app.today`）；課程用 2026 年日期，不受日後年度過濾影響。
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
ADMIN = "承辦"
REQUIRED = ("必修-病安", "必修-感控", "必修-法規")

STAFF = [{"id": f"T0{i}", "name": f"測試員0{i}", "unit": "測試科",
          "done_hours": {c: 0 for c in REQUIRED}} for i in (1, 2, 3)]
COURSES = [
    {"id": "C1", "title": "今天必修", "category": "必修-病安", "date": TODAY, "start": "09:00", "end": "10:00", "capacity": 10},
    {"id": "C2", "title": "今天選修", "category": "選修-臨床", "date": TODAY, "start": "13:00", "end": "14:00", "capacity": 10},
    {"id": "C3", "title": "明天必修", "category": "必修-感控", "date": "2026-12-21", "start": "09:00", "end": "10:00", "capacity": 10},
    {"id": "C4", "title": "昨天必修", "category": "必修-法規", "date": "2026-12-19", "start": "09:00", "end": "10:00", "capacity": 10},
]


class CheckinTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        data = tmp / "data"
        data.mkdir()
        for name, rows in (("staff.json", STAFF), ("courses.json", COURSES), ("external_claims.json", [])):
            (data / name).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.db = tmp / "t.db"
        appmod.init_db(self.db, data)
        patcher = mock.patch.object(appmod, "today", return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = appmod.create_app(self.db).test_client()

    def tearDown(self):
        self._tmp.cleanup()

    # ---------- helpers ----------
    def sql(self, query, *args):
        conn = appmod.connect(self.db)
        try:
            return conn.execute(query, args).fetchall()
        finally:
            conn.close()

    def seed_enroll(self, sid, cid):
        """直接寫報名紀錄，不經 enroll()，避免受報名規則（例如過期課）影響。"""
        self.sql("INSERT INTO enrollment (staff_id, course_id, created_at) VALUES (?, ?, ?)",
                 sid, cid, f"{TODAY}T08:00:00")

    def checked_at(self, sid, cid):
        rows = self.sql("SELECT checked_in_at FROM enrollment WHERE staff_id=? AND course_id=?", sid, cid)
        return rows[0][0] if rows else None

    def earned(self, sid, category):
        rows = self.sql("SELECT hours FROM earned WHERE staff_id=? AND category=?", sid, category)
        return rows[0][0] if rows else 0

    def login(self, who):
        return self.client.post("/whoami", data={"staff_id": who})

    def checkin(self, cid, sid, undo=False, follow=True):
        data = {"undo": "1"} if undo else {}
        return self.client.post(f"/admin/checkin/{cid}/{sid}", data=data, follow_redirects=follow)

    def html(self, resp):
        return resp.get_data(as_text=True)

    # ---------- AC1 未報名 ----------
    def test_not_enrolled_rejected_with_reason(self):
        self.login(ADMIN)
        self.assertIn("未報名", self.html(self.checkin("C1", "T02")))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM enrollment")[0][0], 0)

    def test_cancelled_enrollment_counts_as_not_enrolled(self):
        self.seed_enroll("T01", "C1")
        self.login("T01")
        self.client.post("/courses/C1/cancel")
        self.login(ADMIN)
        self.assertIn("未報名", self.html(self.checkin("C1", "T01")))
        self.assertIsNone(self.checked_at("T01", "C1"))

    def test_unknown_staff_or_course_rejected(self):
        self.login(ADMIN)
        for cid, sid in (("C1", "T99"), ("X99", "T01")):
            with self.subTest(cid=cid, sid=sid):
                resp = self.checkin(cid, sid)
                self.assertNotEqual(resp.status_code, 500)
                self.assertIn("未報名", self.html(resp))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM enrollment WHERE checked_in_at IS NOT NULL")[0][0], 0)

    # ---------- AC2 不重複計 ----------
    def test_duplicate_checkin_counts_once_and_keeps_first_time(self):
        self.seed_enroll("T01", "C1")
        self.login(ADMIN)
        with mock.patch.object(appmod, "now", return_value=f"{TODAY}T09:00:00"):
            self.checkin("C1", "T01")
        with mock.patch.object(appmod, "now", return_value=f"{TODAY}T09:30:00"):
            html = self.html(self.checkin("C1", "T01"))
        self.assertIn("已簽到過", html)
        self.assertEqual(self.checked_at("T01", "C1"), f"{TODAY}T09:00:00")
        self.assertEqual(self.earned("T01", "必修-病安"), 1)

    # ---------- AC3 僅限當天 ----------
    def test_checkin_on_course_day_succeeds(self):
        self.seed_enroll("T01", "C1")
        self.login(ADMIN)
        self.checkin("C1", "T01")
        self.assertIsNotNone(self.checked_at("T01", "C1"))
        self.assertEqual(self.earned("T01", "必修-病安"), 1)

    def test_checkin_other_day_rejected(self):
        self.login(ADMIN)
        for cid in ("C3", "C4"):  # 明天、昨天
            with self.subTest(cid=cid):
                self.seed_enroll("T01", cid)
                self.assertIn("僅限課程當天", self.html(self.checkin(cid, "T01")))
                self.assertIsNone(self.checked_at("T01", cid))

    # ---------- AC4 權限 ----------
    def test_checkin_requires_admin(self):
        self.seed_enroll("T01", "C1")
        self.assertEqual(self.checkin("C1", "T01", follow=False).status_code, 403)  # 未選身分
        self.login("T01")
        self.assertEqual(self.checkin("C1", "T01", follow=False).status_code, 403)  # 同仁幫自己簽
        self.assertIsNone(self.checked_at("T01", "C1"))

    def test_checkin_page_requires_admin(self):
        self.login("T01")
        self.assertEqual(self.client.get("/admin/checkin").status_code, 403)
        self.login(ADMIN)
        self.assertEqual(self.client.get("/admin/checkin").status_code, 200)

    # ---------- AC5 承辦身分 ----------
    def test_admin_option_in_identity_dropdown(self):
        html = self.html(self.client.get("/courses"))
        self.assertIn(f'value="{ADMIN}"', html)
        self.assertLess(self.login(ADMIN).status_code, 400)
        self.assertEqual(self.login("X99").status_code, 400)

    # ---------- AC6 時數歸類 ----------
    def test_elective_checkin_does_not_change_required_gap(self):
        self.seed_enroll("T01", "C2")
        self.login(ADMIN)
        self.checkin("C2", "T01")
        self.assertEqual(self.earned("T01", "選修-臨床"), 1)
        gaps = dict(self.sql("SELECT category, gap FROM gap WHERE staff_id='T01'"))
        self.assertEqual(gaps, {c: 4 for c in REQUIRED})

    # ---------- AC7 取消與撤銷 ----------
    def test_staff_cannot_cancel_after_checkin(self):
        self.seed_enroll("T01", "C1")
        self.login(ADMIN)
        self.checkin("C1", "T01")
        self.login("T01")
        html = self.html(self.client.post("/courses/C1/cancel", follow_redirects=True))
        self.assertIn("已簽到", html)
        self.assertIsNotNone(self.checked_at("T01", "C1"))

    def test_admin_undo_restores_hours_and_allows_recheckin(self):
        self.seed_enroll("T01", "C1")
        self.login(ADMIN)
        self.checkin("C1", "T01")
        self.checkin("C1", "T01", undo=True)
        self.assertIsNone(self.checked_at("T01", "C1"))
        self.assertEqual(self.earned("T01", "必修-病安"), 0)
        self.checkin("C1", "T01")
        self.assertEqual(self.earned("T01", "必修-病安"), 1)

    # ---------- AC8 名單 ----------
    def test_roster_lists_only_enrolled_with_counts(self):
        for sid in ("T01", "T02"):
            self.seed_enroll(sid, "C1")
        self.seed_enroll("T03", "C3")
        self.login(ADMIN)
        self.checkin("C1", "T01")
        html = self.html(self.client.get("/admin/checkin?course=C1"))
        self.assertIn("<td>T01</td>", html)
        self.assertIn("<td>T02</td>", html)
        self.assertNotIn("<td>T03</td>", html)
        self.assertIn("簽到 1/2", html)


if __name__ == "__main__":
    unittest.main()
