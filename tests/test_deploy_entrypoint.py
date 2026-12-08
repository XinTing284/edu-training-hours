"""部署入口：Vercel 需要模組層級的 `app`；資料庫不存在時 auto_init 會自動建庫。"""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod  # noqa: E402
from flask import Flask  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class EntrypointTest(unittest.TestCase):
    def test_module_level_flask_app(self):
        self.assertIsInstance(appmod.app, Flask)

    def test_without_auto_init_missing_db_is_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = appmod.create_app(Path(tmp) / "none.db").test_client()
            self.assertEqual(client.get("/courses").status_code, 500)

    def test_auto_init_builds_db_once_under_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "auto.db"
            flask_app = appmod.create_app(db, auto_init=True)
            codes, barrier = [], threading.Barrier(5)

            def hit():
                barrier.wait()
                codes.append(flask_app.test_client().get("/courses").status_code)

            threads = [threading.Thread(target=hit) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(codes, [200] * 5)
            conn = appmod.connect(db)
            self.assertGreater(conn.execute("SELECT COUNT(*) FROM course").fetchone()[0], 0)
            conn.close()

    def test_vercel_env_uses_tmp_db(self):
        env = {**os.environ, "VERCEL": "1"}
        env.pop("TRAINING_DB", None)
        out = subprocess.run([sys.executable, "-c", "import app; print(app.DEFAULT_DB.as_posix())"],
                             cwd=ROOT, env=env, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "/tmp/training.db")


if __name__ == "__main__":
    unittest.main()
