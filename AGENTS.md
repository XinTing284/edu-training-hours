# AGENTS.md

院內教育訓練學分網站（Flask + SQLite，多人輪流操作）。
同仁端：報名院內課（擋額滿／時段衝突）、看個人必修缺口。
承辦端：簽到、審核院外申報、各單位達標儀表板、匯出未達標名單 CSV。

## 指令（Python 3.12，唯一依賴 Flask，見 `requirements.txt`）

```bash
pip install -r requirements.txt
python app.py init            # 由 data/*.json 建 training.db（已存在會拒絕）
python app.py init --reset    # 刪庫重建：清掉所有報名、簽到、審核紀錄
python app.py run             # http://127.0.0.1:5000，--host/--port 可改
python -m unittest discover -s tests -v                               # 全部測試
python -m unittest tests.test_us1_enroll.EnrollRulesTest.test_full_rejected  # 單一測試
```

測試用 `tests/` 內建的合成 fixture 建暫存 DB，不碰 `training.db` 和 `data/`。
`stderr` 的 JSON lines 是應用 log（只記代碼），不是錯誤。

## 架構

- `app.py` 單檔：`SCHEMA`（table + view）、`init_db`、領域函式 `enroll` / `submit_claim` / `claim_flags` / `audited_write` / `unmet_rows`、
  `create_app()` 內的路由。`templates/` 是 Jinja 頁面，`base.html` 放共用 nav、身分切換、CSS。
- **學分計算全在 SQL view**：`earned` = `base_hours` + 已簽到課程 + `status='核准'` 的申報，院內課與申報只算 2026 年度（view 內寫死 `'2026-%'`）；
  `gap` = `requirement` × staff 的缺口。頁面、儀表板、CSV 都讀 `gap`，改規則只改 view。
- **報名一致性**：`enroll()` 用 `BEGIN IMMEDIATE` 拿寫入鎖，再檢查重複 → 名額 → 時段衝突
  （同日且 `start < 新.end AND 新.start < end`，首尾相接不算），最後才寫入。不要拆成多個交易。
- 連線用 autocommit（`isolation_level=None`），需要交易的地方自己 `BEGIN`。
- 身分＝`session["staff_id"]`（右上角下拉選），**沒有登入驗證**。值是員工編號或特殊值 `ADMIN`（「承辦」）。
  `require_me()` 只收同仁、`require_admin()` 只收承辦（否則 403）。所有 `/admin/*`（簽到、審核、儀表板、匯出、異動紀錄）都套 `require_admin()`。
- 每類必修 4 小時（README US-3 已確認），在 `DEFAULT_REQUIREMENTS`。
- 「今天」＝台灣時間：`today()`／`now()` 用固定 UTC+8 的 `TW`。院外申報狀態值是 `待審`／`核准`／`退回`。
- 院外審核（README US-4）：查無員工、證書號已被另一筆核准、日期非 `CLAIM_YEAR` 年、時數 > `CLAIM_MAX_HOURS`
  任一命中就**拒絕核准**並顯示原因（`claim_flags` 是唯一規則來源）。證書號**先核准者勝**（PM 12-08，口頭確認，README 尚未記載）：
  待審／退回不佔號；DB 唯一索引 `one_approved_cert` 保證同號最多一筆「核准」，`review` 接 `IntegrityError`。
- 異動紀錄（US-6）：`audit` 表（`ts`, `actor`, `action`, `target`）。簽到／審核的 UPDATE 一律走
  `audited_write()`，與紀錄同一交易、只在真的改到資料時寫。**新增寫入動作要記錄就用它，不要直接 UPDATE。**
  舊的 `training.db` 沒有 `audit` 表，要 `python app.py init --reset`。
- 規格衝突時以 `README.md`（PM 維護）為準。

## 工單進度

- US-1 課程列表與報名 ✅：驗收條件寫在 `tests/test_us1_enroll.py` 的 docstring（AC1–AC7）。
  AC6 取消報名補測試；AC7 過期課程拒絕報名（`today()` 比對 `course.date`，測試用 `mock.patch` 固定日期）。
- US-2 簽到 ✅：驗收條件在 `tests/test_us2_checkin.py` 的 docstring（AC1–AC8）。
  `toggle_checkin` 依序檢查：未報名 → 撤銷（不限日期）→ 非課程當天 → 已簽到過；
  簽到用 `... AND checked_in_at IS NULL` 的 UPDATE，重複／並行送出都保留第一次時間。
- US-3 個人學分 ✅：驗收條件在 `tests/test_us3_credits.py` 的 docstring（AC1–AC8），用 `data/` 題目包建暫存 DB。
  `/me` 顯示三類必修「還差 X 小時／已達標」（小數 1 位）與總完成時數（`earned` 全類別加總，含選修）。
- US-4 院外申報與審核 ✅：`tests/test_us4_review.py`（AC1–AC5）。同仁在 `/me` 申報（`submit_claim` 只擋格式，
  代碼接續 `X###`），四條業務規則在核准時由 `claim_flags` 擋。
- US-5 單位達標儀表 ✅：`tests/test_us5_dashboard.py`（AC1–AC4）。每次載入直接讀 `gap` view，沒有快取。
- US-6 匯出與異動紀錄 ✅：`tests/test_us6_export_audit.py`（AC1–AC5）。`/admin/audit` 顯示最近 500 筆。

## 資料（`data/`，全部為虛構資料，UTF-8 JSON 陣列）

| 檔案                   | 筆數 | 主鍵                  | 欄位                                                                             |
| ---------------------- | ---- | --------------------- | -------------------------------------------------------------------------------- |
| `courses.json`         | 20   | `id`（`K001`…）       | `title`, `category`, `date`(YYYY-MM-DD), `start`/`end`(HH:MM), `capacity`        |
| `staff.json`           | 40   | `id`（`U001`…`U040`） | `name`, `unit`, `done_hours`（物件：類別 → 已完成時數）                          |
| `external_claims.json` | 24   | `id`（`X001`…）       | `staff`(→ `staff.id`), `category`, `title`, `date`, `hours`, `cert_no`, `status` |

- **類別字串是跨檔 join key**，格式 `必修-XX` / `選修-XX`：
  必修 = `必修-病安`、`必修-感控`、`必修-法規`；選修 = `選修-臨床`、`選修-資訊`。
- `staff.done_hours` 只有三個**必修**類別的 key，沒有選修。
- 單位（`unit`）：`5A`、`6B`、`急診`、`藥劑部`、`資訊室`。
- 課程日期範圍 2026-12-15 ~ 2027-01-02（跨年）。
- `status` 目前全部是 `待審`。

## 已知資料地雷（寫審核／排課邏輯時必須處理，不要假設資料乾淨）

- `external_claims` 有 `staff = U041`，**不存在於 `staff.json`**（孤兒外鍵）。
- `cert_no` 重複：`CERT-2026-8569`（X003、X007）、`CERT-2026-4073`（X012、X020），且分屬不同員工。
- 申報日期最早 2025-12-20，可能落在認列期間外；`hours` 有 12 小時的離群值。
- 申報含 `選修-資訊`，但 `done_hours` 沒有選修 key——累加時需處理缺 key。
- 課程時段重疊：K006 與 K010、K011 與 K013（同日同時段）。

## 個資規則

`staff.json` 含 `name` 欄位（虛構，但仍會觸發 `~/.claude/hooks/phi-*` 掃描）。
分析時以 `id` 運算、只輸出彙總或 ID，不要把姓名列印或送到外部服務；
需要更多樣本時自己造假資料。
