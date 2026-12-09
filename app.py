"""院內教育訓練學分系統：同仁報名／學分缺口；承辦簽到／院外審核／達標儀表板／未達標匯出。

用法：
    python app.py init [--reset]   從 data/*.json 建立 training.db
    python app.py run [--port N]   啟動網站（預設 http://127.0.0.1:5000）
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for

ROOT = Path(__file__).parent
ON_VERCEL = bool(os.environ.get("VERCEL"))
# Vercel 只有 /tmp 可寫且不保留：每個執行個體第一次請求時從 data/ 重建（只適合展示，資料會重置）
DEFAULT_DB = Path(os.environ.get("TRAINING_DB") or ("/tmp/training.db" if ON_VERCEL else ROOT / "training.db"))
DEFAULT_DATA = ROOT / "data"

# 每類必修要求時數（README US-3 確認 4 小時）；init 後可直接改 requirement 表。
DEFAULT_REQUIREMENTS = {"必修-病安": 4, "必修-感控": 4, "必修-法規": 4}
# 院外申報核准門檻（README US-4：任一命中即拒絕核准）
CLAIM_YEAR = "2026"
CLAIM_MAX_HOURS = 8
# 承辦身分：身分下拉選單的特殊值，存在 session["staff_id"]（不是員工編號）
ADMIN = "承辦"
# 院外申報可選類別（與 course.category、requirement 同一組 join key）
CATEGORIES = ("必修-病安", "必修-感控", "必修-法規", "選修-臨床", "選修-資訊")
# 「今天」一律用台灣時間；台灣沒有日光節約，固定 UTC+8 即可（Windows 不必裝 tzdata）
TW = timezone(timedelta(hours=8), "Asia/Taipei")

SCHEMA = """
CREATE TABLE staff (id TEXT PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL);
CREATE TABLE base_hours (
  staff_id TEXT NOT NULL REFERENCES staff(id), category TEXT NOT NULL, hours REAL NOT NULL,
  PRIMARY KEY (staff_id, category));
CREATE TABLE course (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL,
  date TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
  hours REAL NOT NULL, capacity INTEGER NOT NULL CHECK (capacity > 0));
CREATE TABLE enrollment (
  staff_id TEXT NOT NULL REFERENCES staff(id), course_id TEXT NOT NULL REFERENCES course(id),
  created_at TEXT NOT NULL, checked_in_at TEXT,
  PRIMARY KEY (staff_id, course_id));
-- claim.staff_id 不加外鍵：來源資料有不存在的員工編號，要能匯入後由承辦退回
CREATE TABLE claim (
  id TEXT PRIMARY KEY, staff_id TEXT NOT NULL, category TEXT NOT NULL, title TEXT NOT NULL,
  date TEXT NOT NULL, hours REAL NOT NULL, cert_no TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('待審', '核准', '退回')), reviewed_at TEXT);
-- 證書號先核准者勝（PM 12-08）：同號只能有一筆「核准」；由 DB 擋，兩位承辦同時核准也不會雙核准
CREATE UNIQUE INDEX one_approved_cert ON claim(cert_no) WHERE status = '核准';
CREATE TABLE requirement (category TEXT PRIMARY KEY, hours REAL NOT NULL);
-- 異動紀錄（README US-6）：簽到與審核動作；只記代碼，不記姓名
CREATE TABLE audit (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL);

-- 每人每類已取得時數 = 既有時數 + 已簽到院內課 + 核准的院外申報；只算 2026 年度（README 決策 12-08）
-- 年度寫死 '2026-%'：SCHEMA 是靜態字串，換年度要同步改這裡和 CLAIM_YEAR
CREATE VIEW earned AS
SELECT staff_id, category, SUM(hours) AS hours FROM (
  SELECT staff_id, category, hours FROM base_hours
  UNION ALL
  SELECT e.staff_id, c.category, c.hours FROM enrollment e JOIN course c ON c.id = e.course_id
   WHERE e.checked_in_at IS NOT NULL AND c.date LIKE '2026-%'
  UNION ALL
  SELECT staff_id, category, hours FROM claim WHERE status = '核准' AND date LIKE '2026-%'
) GROUP BY staff_id, category;

-- 每人每類必修缺口
CREATE VIEW gap AS
SELECT s.id AS staff_id, s.name, s.unit, r.category, r.hours AS required,
       COALESCE(e.hours, 0) AS earned, MAX(r.hours - COALESCE(e.hours, 0), 0) AS gap
  FROM staff s CROSS JOIN requirement r
  LEFT JOIN earned e ON e.staff_id = s.id AND e.category = r.category;
"""


def log(event: str, **fields) -> None:
    """結構化 log（JSON lines → stderr），只記代碼，不記姓名。"""
    print(json.dumps({"ts": now(), "event": event, **fields}, ensure_ascii=False), file=sys.stderr)


def now() -> str:
    return datetime.now(TW).isoformat(timespec="seconds")


def today() -> str:
    """台灣時間的 YYYY-MM-DD，與 course.date 同格式可直接字串比較；測試會 patch 這個函式。"""
    return datetime.now(TW).date().isoformat()


def minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=10)  # autocommit；交易自己 BEGIN
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: Path, data_dir: Path, reset: bool = False) -> None:
    if db_path.exists():
        if not reset:
            sys.exit(f"錯誤：{db_path} 已存在。要重建請加 --reset（會清掉所有報名與審核紀錄）。")
        db_path.unlink()
    load = lambda name: json.loads((data_dir / name).read_text(encoding="utf-8"))
    staff, courses, claims = load("staff.json"), load("courses.json"), load("external_claims.json")

    conn = connect(db_path)
    conn.executescript(SCHEMA)
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO staff VALUES (?,?,?)", [(s["id"], s["name"], s["unit"]) for s in staff])
    conn.executemany("INSERT INTO base_hours VALUES (?,?,?)",
                     [(s["id"], cat, h) for s in staff for cat, h in s["done_hours"].items()])
    conn.executemany("INSERT INTO course VALUES (?,?,?,?,?,?,?,?)", [
        (c["id"], c["title"], c["category"], c["date"], c["start"], c["end"],
         (minutes(c["end"]) - minutes(c["start"])) / 60, c["capacity"]) for c in courses])
    conn.executemany("INSERT INTO claim (id, staff_id, category, title, date, hours, cert_no, status) "
                     "VALUES (?,?,?,?,?,?,?,?)", [
        (x["id"], x["staff"], x["category"], x["title"], x["date"], x["hours"], x["cert_no"], x["status"])
        for x in claims])
    conn.executemany("INSERT INTO requirement VALUES (?,?)", DEFAULT_REQUIREMENTS.items())
    conn.execute("COMMIT")
    conn.close()
    log("db_init", staff=len(staff), courses=len(courses), claims=len(claims))


class EnrollError(Exception):
    pass


def enroll(conn: sqlite3.Connection, staff_id: str, course_id: str) -> None:
    """報名。BEGIN IMMEDIATE 先拿寫入鎖，名額檢查與寫入之間不會被別人插隊。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        c = conn.execute("SELECT * FROM course WHERE id = ?", (course_id,)).fetchone()
        if c is None:
            raise EnrollError("查無此課程")
        if c["date"] < today():
            raise EnrollError("課程已結束，不可報名")
        if conn.execute("SELECT 1 FROM enrollment WHERE staff_id=? AND course_id=?",
                        (staff_id, course_id)).fetchone():
            raise EnrollError("已報名過這堂課")
        taken = conn.execute("SELECT COUNT(*) FROM enrollment WHERE course_id=?", (course_id,)).fetchone()[0]
        if taken >= c["capacity"]:
            raise EnrollError(f"名額已滿（{taken}/{c['capacity']}）")
        clash = conn.execute(
            """SELECT c.id, c.title, c.start, c.end FROM enrollment e JOIN course c ON c.id = e.course_id
                WHERE e.staff_id = ? AND c.date = ? AND c.start < ? AND ? < c.end""",
            (staff_id, c["date"], c["end"], c["start"])).fetchone()
        if clash:
            raise EnrollError(f"時段衝突：已報名 {clash['id']} {clash['title']}（{clash['start']}–{clash['end']}）")
        conn.execute("INSERT INTO enrollment (staff_id, course_id, created_at) VALUES (?,?,?)",
                     (staff_id, course_id, now()))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log("enroll", staff=staff_id, course=course_id)


def audited_write(conn: sqlite3.Connection, sql: str, params: tuple,
                  actor: str, action: str, target: str) -> int:
    """執行一個 UPDATE，有改到資料才寫異動紀錄；兩者同一交易，不會有動作沒紀錄。回傳影響列數。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = conn.execute(sql, params).rowcount
        if n:
            conn.execute("INSERT INTO audit (ts, actor, action, target) VALUES (?,?,?,?)",
                         (now(), actor, action, target))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return n


class ClaimError(Exception):
    pass


def submit_claim(conn: sqlite3.Connection, staff_id: str, form) -> str:
    """同仁申報院外研習，狀態「待審」。這裡只擋格式；時數／年份／證書號規則在核准時由 claim_flags 擋。"""
    category = (form.get("category") or "").strip()
    title = (form.get("title") or "").strip()
    day = (form.get("date") or "").strip()
    cert_no = (form.get("cert_no") or "").strip()
    if category not in CATEGORIES:
        raise ClaimError("類別不正確")
    if not title or not cert_no:
        raise ClaimError("研習名稱與證明編號必填")
    try:
        if datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day:
            raise ValueError
    except ValueError:
        raise ClaimError("日期格式須為 YYYY-MM-DD") from None
    try:
        hours = float(form.get("hours") or "")
    except ValueError:
        raise ClaimError("時數須為數字") from None
    if not 0 < hours < 1000:  # nan 也會在這裡被擋
        raise ClaimError("時數須大於 0")
    conn.execute("BEGIN IMMEDIATE")  # 取號與寫入同一把鎖，並行送出不會撞號
    try:
        last = conn.execute("SELECT MAX(CAST(SUBSTR(id, 2) AS INTEGER)) FROM claim WHERE id GLOB 'X[0-9]*'").fetchone()[0]
        cid = f"X{(last or 0) + 1:03d}"
        conn.execute("INSERT INTO claim (id, staff_id, category, title, date, hours, cert_no, status) "
                     "VALUES (?,?,?,?,?,?,?, '待審')", (cid, staff_id, category, title, day, hours, cert_no))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log("claim_submit", staff=staff_id, claim=cid)
    return cid


def claim_flags(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """院外申報不可核准的原因：查無員工、證書號已被另一筆核准、日期非認列年度、時數超過上限。空 list = 可核准。"""
    flags: dict[str, list[str]] = {}
    taken = dict(conn.execute("SELECT cert_no, id FROM claim WHERE status = '核准'").fetchall())
    rows = conn.execute("SELECT c.*, s.id AS known FROM claim c LEFT JOIN staff s ON s.id = c.staff_id")
    for r in rows:
        f = []
        if r["known"] is None:
            f.append("查無此員工")
        if taken.get(r["cert_no"], r["id"]) != r["id"]:
            f.append(f"證書號重複（已被 {taken[r['cert_no']]} 核准）")
        if not r["date"].startswith(CLAIM_YEAR + "-"):
            f.append(f"日期非 {CLAIM_YEAR} 年")
        if r["hours"] > CLAIM_MAX_HOURS:
            f.append(f"時數超過 {CLAIM_MAX_HOURS}")
        flags[r["id"]] = f
    return flags


def unmet_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM gap WHERE gap > 0 ORDER BY unit, staff_id, category").fetchall()


def create_app(db_path: Path = DEFAULT_DB, auto_init: bool = False) -> Flask:
    """auto_init=True：資料庫不存在時自動從 data/ 建立（Vercel 用）。"""
    app = Flask(__name__)
    secret = os.environ.get("TRAINING_SECRET_KEY")
    if not secret and ON_VERCEL:
        log("config_warning", detail="TRAINING_SECRET_KEY 未設定：多個執行個體間登入身分會失效")
    app.secret_key = secret or os.urandom(24)
    app.config["DB_PATH"] = db_path
    init_lock = threading.Lock()

    def ensure_db(path: Path) -> None:
        if not auto_init:
            if not path.exists():
                abort(500, "資料庫不存在，請先執行 python app.py init")
            return
        with init_lock:  # 同一執行個體的並行請求不能看到建到一半的資料庫
            if not path.exists():
                init_db(path, DEFAULT_DATA)

    def db() -> sqlite3.Connection:
        if "db" not in g:
            path = Path(app.config["DB_PATH"])
            ensure_db(path)
            g.db = connect(path)
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        if (conn := g.pop("db", None)) is not None:
            conn.close()

    @app.context_processor
    def inject_user():
        sid = session.get("staff_id")
        me = db().execute("SELECT * FROM staff WHERE id=?", (sid,)).fetchone() if sid else None
        everyone = db().execute("SELECT id, name, unit FROM staff ORDER BY id").fetchall()
        return {"me": me, "everyone": everyone, "ADMIN": ADMIN, "is_admin": sid == ADMIN}

    def require_me() -> str:
        sid = session.get("staff_id")
        if not sid or sid == ADMIN:
            flash("請先在右上角選擇您的身分", "error")
            abort(redirect(url_for("courses")))
        return sid

    def require_admin() -> None:
        if session.get("staff_id") != ADMIN:
            abort(403, "僅限承辦身分，請在右上角切換為「承辦」")

    @app.post("/whoami")
    def whoami():
        sid = request.form.get("staff_id") or None
        if sid and sid != ADMIN and not db().execute("SELECT 1 FROM staff WHERE id=?", (sid,)).fetchone():
            abort(400, "查無此員工")
        session["staff_id"] = sid
        return redirect(request.referrer or url_for("courses"))

    @app.get("/")
    def index():
        return redirect(url_for("courses"))

    # ---------- 同仁端 ----------
    @app.get("/courses")
    def courses():
        cat = request.args.get("category", "")
        sid = session.get("staff_id")
        rows = db().execute(
            """SELECT c.*, COUNT(e.staff_id) AS taken,
                      MAX(e.staff_id = :sid) AS mine
                 FROM course c LEFT JOIN enrollment e ON e.course_id = c.id
                WHERE (:cat = '' OR c.category = :cat)
                GROUP BY c.id ORDER BY c.date, c.start""", {"cat": cat, "sid": sid}).fetchall()
        cats = [r[0] for r in db().execute("SELECT DISTINCT category FROM course ORDER BY category")]
        return render_template("courses.html", rows=rows, cats=cats, cat=cat)

    @app.post("/courses/<course_id>/enroll")
    def do_enroll(course_id):
        sid = require_me()
        try:
            enroll(db(), sid, course_id)
            flash(f"報名成功：{course_id}", "ok")
        except EnrollError as e:
            flash(f"報名失敗：{e}", "error")
        return redirect(request.referrer or url_for("courses"))

    @app.post("/courses/<course_id>/cancel")
    def cancel(course_id):
        sid = require_me()
        n = db().execute("DELETE FROM enrollment WHERE staff_id=? AND course_id=? AND checked_in_at IS NULL",
                         (sid, course_id)).rowcount
        flash("已取消報名" if n else "無法取消（未報名或已簽到）", "ok" if n else "error")
        if n:
            log("cancel", staff=sid, course=course_id)
        return redirect(request.referrer or url_for("me"))

    @app.get("/me")
    def me():
        sid = require_me()
        gaps = db().execute("SELECT * FROM gap WHERE staff_id=? ORDER BY category", (sid,)).fetchall()
        mine = db().execute("""SELECT c.*, e.checked_in_at FROM enrollment e JOIN course c ON c.id=e.course_id
                                WHERE e.staff_id=? ORDER BY c.date, c.start""", (sid,)).fetchall()
        claims = db().execute("SELECT * FROM claim WHERE staff_id=? ORDER BY date", (sid,)).fetchall()
        total = db().execute("SELECT COALESCE(SUM(hours), 0) FROM earned WHERE staff_id=?", (sid,)).fetchone()[0]
        return render_template("me.html", gaps=gaps, mine=mine, claims=claims, total=total,
                               categories=CATEGORIES)

    @app.post("/me/claims")
    def new_claim():
        sid = require_me()
        try:
            flash(f"已送出申報 {submit_claim(db(), sid, request.form)}，待承辦審核", "ok")
        except ClaimError as e:
            flash(f"申報失敗：{e}", "error")
        return redirect(url_for("me"))

    # ---------- 承辦端 ----------
    @app.get("/admin/checkin")
    def checkin():
        require_admin()
        course_list = db().execute("""SELECT c.*, COUNT(e.staff_id) AS taken,
                                             COUNT(e.checked_in_at) AS arrived
                                        FROM course c LEFT JOIN enrollment e ON e.course_id=c.id
                                       GROUP BY c.id ORDER BY c.date, c.start""").fetchall()
        cid = request.args.get("course") or (course_list[0]["id"] if course_list else None)
        roster = db().execute("""SELECT s.id, s.name, s.unit, e.checked_in_at FROM enrollment e
                                   JOIN staff s ON s.id=e.staff_id WHERE e.course_id=? ORDER BY s.id""",
                              (cid,)).fetchall()
        return render_template("checkin.html", course_list=course_list, cid=cid, roster=roster, today=today())

    @app.post("/admin/checkin/<course_id>/<staff_id>")
    def toggle_checkin(course_id, staff_id):
        require_admin()
        undo = request.form.get("undo") == "1"
        conn = db()
        row = conn.execute("""SELECT c.date FROM enrollment e JOIN course c ON c.id=e.course_id
                               WHERE e.course_id=? AND e.staff_id=?""", (course_id, staff_id)).fetchone()
        if row is None:
            flash(f"{staff_id} 未報名 {course_id}，不能簽到", "error")
        elif undo:  # 撤銷不限日期，方便事後更正
            audited_write(conn, "UPDATE enrollment SET checked_in_at=NULL WHERE course_id=? AND staff_id=? "
                          "AND checked_in_at IS NOT NULL", (course_id, staff_id),
                          ADMIN, "撤銷簽到", f"{course_id}/{staff_id}")
            log("checkin_undo", staff=staff_id, course=course_id)
            flash(f"已撤銷 {staff_id} 的簽到", "ok")
        elif row["date"] != today():
            flash(f"僅限課程當天簽到（{course_id} 上課日 {row['date']}）", "error")
        # 只更新尚未簽到的列：重複送出（含並行）都保留第一次時間
        elif audited_write(conn, "UPDATE enrollment SET checked_in_at=? WHERE course_id=? AND staff_id=? "
                           "AND checked_in_at IS NULL", (now(), course_id, staff_id),
                           ADMIN, "簽到", f"{course_id}/{staff_id}"):
            log("checkin", staff=staff_id, course=course_id)
            flash(f"{staff_id} 簽到成功", "ok")
        else:
            flash(f"{staff_id} 已簽到過，不重複計時數", "error")
        return redirect(url_for("checkin", course=course_id))

    @app.get("/admin/claims")
    def claims():
        require_admin()
        status = request.args.get("status", "待審")
        rows = db().execute("""SELECT c.*, s.name, s.unit FROM claim c LEFT JOIN staff s ON s.id=c.staff_id
                                WHERE (:st = '全部' OR c.status = :st) ORDER BY c.id""", {"st": status}).fetchall()
        return render_template("claims.html", rows=rows, status=status, flags=claim_flags(db()))

    @app.post("/admin/claims/<claim_id>")
    def review(claim_id):
        require_admin()
        decision = request.form.get("decision")
        if decision not in ("核准", "退回", "待審"):
            abort(400, "decision 必須是 核准／退回／待審")
        if decision == "核准" and (reasons := claim_flags(db()).get(claim_id)):
            flash(f"{claim_id} 不能核准：{'、'.join(reasons)}", "error")
            return redirect(request.referrer or url_for("claims"))
        try:
            n = audited_write(db(), "UPDATE claim SET status=?, reviewed_at=? WHERE id=?",
                              (decision, None if decision == "待審" else now(), claim_id),
                              ADMIN, decision, claim_id)
        except sqlite3.IntegrityError:  # 檢查後、寫入前被別人搶先核准同號
            flash(f"{claim_id} 不能核准：證書號重複（同號已被核准）", "error")
            return redirect(request.referrer or url_for("claims"))
        if not n:
            abort(404)
        log("claim_review", claim=claim_id, decision=decision)
        flash(f"{claim_id} → {decision}", "ok")
        return redirect(request.referrer or url_for("claims"))

    @app.get("/admin/dashboard")
    def dashboard():
        require_admin()
        conn = db()
        cats = [r[0] for r in conn.execute("SELECT category FROM requirement ORDER BY category")]
        units = conn.execute(
            """SELECT unit, COUNT(*) AS head,
                      SUM(id NOT IN (SELECT staff_id FROM gap WHERE gap > 0)) AS met_all
                 FROM staff GROUP BY unit ORDER BY unit""").fetchall()
        per_cat = {(r["unit"], r["category"]): r for r in conn.execute(
            "SELECT unit, category, SUM(gap = 0) AS met, SUM(gap) AS short FROM gap GROUP BY unit, category")}
        reqs = dict(conn.execute("SELECT category, hours FROM requirement").fetchall())
        return render_template("dashboard.html", cats=cats, units=units, per_cat=per_cat, reqs=reqs)

    @app.get("/admin/export/unmet.csv")
    def export_unmet():
        require_admin()
        conn = db()
        cats = [r[0] for r in conn.execute("SELECT category FROM requirement ORDER BY category")]
        people: dict[str, dict] = {}
        for r in unmet_rows(conn):
            p = people.setdefault(r["staff_id"], {"員工編號": r["staff_id"], "姓名": r["name"], "單位": r["unit"]})
            p[f"{r['category']}缺口"] = r["gap"]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=["員工編號", "姓名", "單位", *[f"{c}缺口" for c in cats]], restval=0)
        w.writeheader()
        w.writerows(people.values())
        log("export_unmet", rows=len(people))
        return Response("﻿" +buf.getvalue(), mimetype="text/csv",  # BOM 讓 Excel 正確顯示中文
                        headers={"Content-Disposition": "attachment; filename=unmet.csv"})

    @app.get("/admin/audit")
    def audit():
        require_admin()
        rows = db().execute("SELECT * FROM audit ORDER BY id DESC LIMIT 500").fetchall()
        return render_template("audit.html", rows=rows)

    return app


# Vercel 的 Flask 入口：在 app.py 找模組層級的 `app`。本機 `python app.py run` 不使用這個實例。
app = create_app(DEFAULT_DB, auto_init=ON_VERCEL)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="院內教育訓練學分系統")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init", help="從 data/*.json 建立資料庫")
    pi.add_argument("--data", type=Path, default=DEFAULT_DATA)
    pi.add_argument("--reset", action="store_true", help="刪除既有資料庫後重建")
    pr = sub.add_parser("run", help="啟動網站")
    pr.add_argument("--host", default="127.0.0.1")
    pr.add_argument("--port", type=int, default=5000)
    a = p.parse_args(argv)
    if a.cmd == "init":
        init_db(a.db, a.data, a.reset)
    else:
        create_app(a.db).run(host=a.host, port=a.port)


if __name__ == "__main__":
    main()
