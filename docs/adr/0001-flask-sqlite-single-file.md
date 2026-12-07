# 0001 Flask + SQLite 單檔架構

日期：2026-12-07　狀態：採用

## 決策
`app.py` 單檔 Flask 3 + 標準函式庫 `sqlite3`（不用 ORM），伺服器端 Jinja 渲染，不做前端框架。
學分計算放在 SQL view（`earned`、`gap`），報名用 `BEGIN IMMEDIATE` 防超賣。

## 理由
- 需求是多人輪流使用的內部小站，資料量數十人到數百人；SQLite 單檔即可，免架 DB。
- 機器上已有 Flask 3.1，唯一外部依賴；Node 只有 v16，不適合新前端工具鏈。
- 缺口計算在頁面、儀表板、CSV 三處共用，放 view 才能只有一份規則。
- SQLite 寫入是整庫鎖，`BEGIN IMMEDIATE` 讓「檢查名額 → 寫入」成為原子操作，比應用層鎖簡單。

## 放棄的方案
- SQLAlchemy／ORM：多一層抽象，查詢都是簡單 SQL，不值得。
- SPA（React/Vue）＋ JSON API：頁面互動只有表單送出，增加建置流程與程式量。
- `UNIQUE` / trigger 擋名額：trigger 能擋但錯誤訊息難轉成使用者看得懂的原因。

## 已知限制
沒有登入與權限；承辦頁任何人都進得去。正式上線前需要接院內帳號（SSO/LDAP）。
