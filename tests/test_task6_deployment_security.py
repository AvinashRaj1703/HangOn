import asyncio
import json
import os
import tempfile
import unittest


class Task6DeploymentSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task6.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"
        os.environ["SERVER_URL"] = "https://sajag.kaimur.gov.in"
        os.environ["DISTRICT_NAME"] = "Kaimur (Bhabhua)"

        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("SERVER_URL", None)
        os.environ.pop("DISTRICT_NAME", None)
        cls.tmpdir.cleanup()

    def test_cors_restricts_wildcard_and_uses_configured_server_url(self):
        origins = self.server.get_allowed_cors_origins()
        self.assertNotIn("*", origins)
        self.assertIn("https://sajag.kaimur.gov.in", origins)

    def test_health_check_verifies_db_and_does_not_leak_counts(self):
        res = asyncio.run(self.server.health_check())
        self.assertEqual(res["status"], "healthy")
        self.assertEqual(res["database"], "ok")
        self.assertEqual(res["district"], "Kaimur (Bhabhua)")
        for forbidden_key in ("active_targets", "active_police_controllers", "district_stations_count", "concurrent_streams"):
            self.assertNotIn(forbidden_key, res)

    def test_generic_error_handler_does_not_leak_exception_text(self):
        req = type("Req", (), {"url": type("U", (), {"path": "/test"})()})()
        resp = asyncio.run(self.server.global_exception_handler(req, RuntimeError("SENSITIVE_DB_PATH_XYZ")))
        self.assertEqual(resp.status_code, 500)
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(body["error"], "Internal server error.")
        self.assertNotIn("SENSITIVE_DB_PATH_XYZ", resp.body.decode("utf-8"))

    def test_no_hardcoded_render_url_and_vps_artifacts_present(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in (
            "target_web.html",
            "dashboard.html",
            "desktop/Program.cs",
            "desktop/config.json",
            "android/app/src/main/java/com/sos112/system/MainActivity.java",
            "android/app/src/main/java/com/sos112/system/SosForegroundService.java",
            "android/app/src/main/assets/target_web.html",
        ):
            with open(os.path.join(repo_dir, rel), "r", encoding="utf-8") as f:
                self.assertNotIn("hangon-k31m.onrender.com", f.read(), f"Render URL found in {rel}")

        for req_file in (
            "docker-compose.yml",
            "deploy/Caddyfile",
            "deploy/nginx.conf",
            "scripts/daily_backup.sh",
            ".env.example",
            "render.yaml",
        ):
            self.assertTrue(os.path.exists(os.path.join(repo_dir, req_file)), f"Missing {req_file}")

        with open(os.path.join(repo_dir, "render.yaml"), "r", encoding="utf-8") as f:
            self.assertIn("DEMO ONLY", f.read().upper())


if __name__ == "__main__":
    unittest.main()
