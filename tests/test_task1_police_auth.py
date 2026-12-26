import asyncio
import os
import subprocess
import sys
import tempfile
import unittest

import pyotp


class Task1PoliceAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task1.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"
        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_refuses_missing_or_weak_server_secret(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for bad_val in ["", "SP-DISTRICT-PILOT-2026", "short-secret"]:
            env = os.environ.copy()
            if bad_val == "":
                env.pop("SERVER_SECRET", None)
            else:
                env["SERVER_SECRET"] = bad_val
            res = subprocess.run(
                [sys.executable, "-c", "import server"],
                cwd=repo_dir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0, f"Server should refuse secret={bad_val!r}")

    def test_legacy_and_forged_tokens_rejected(self):
        self.assertIsNone(self.server.verify_police_token("TOKEN-KAIMUR-123"))
        self.assertIsNone(self.server.verify_police_token("AUTH-KAIMUR-123"))
        self.assertIsNone(self.server.verify_police_token("SP-DISTRICT-PILOT-2026"))
        self.assertIsNone(self.server.verify_police_token("PNO-1:STN-BHABHUA:9999999999:badsignature"))

    def test_enroll_register_approve_login_totp_ratelimit_and_revoke(self):
        db = self.sajag_db
        srv = self.server

        class Req:
            def __init__(self, body, ip="10.10.0.1"):
                self._body = body
                self.headers = {}
                self.client = type("C", (), {"host": ip})()
            async def json(self):
                return self._body

        async def scenario():
            # 1. Admin enroll generates one-time 48h code (hash only in DB)
            code, _ = db.create_enrollment_code("PNO-7001", "STN-MOHANIA", hours=48)
            with db.get_db_conn() as conn:
                row = conn.execute("SELECT code_hash FROM enrollment_codes WHERE officer_id='PNO-7001'").fetchone()
                self.assertNotEqual(row["code_hash"], code)

            # 2. Officer registers -> pending
            reg = await srv.police_official_register(Req({
                "officer_name": "Insp. Mohan",
                "officer_id": "PNO-7001",
                "station_id": "STN-MOHANIA",
                "enrollment_code": code,
                "password": "StrongPassword!123",
            }))
            self.assertEqual(reg.status_code, 201)

            # Reusing same one-time code fails
            reg2 = await srv.police_official_register(Req({
                "officer_name": "Insp. Mohan",
                "officer_id": "PNO-7001",
                "station_id": "STN-MOHANIA",
                "enrollment_code": code,
                "password": "StrongPassword!123",
            }))
            self.assertEqual(reg2.status_code, 400)

            # Pending officer cannot log in
            pending_login = await srv.police_official_auth(Req({
                "officer_id": "PNO-7001",
                "password": "StrongPassword!123",
            }))
            self.assertEqual(pending_login.status_code, 403)

            # 3. Admin approves -> login succeeds, station comes strictly from DB
            ok, _ = db.approve_officer("PNO-7001")
            self.assertTrue(ok)
            login_ok = await srv.police_official_auth(Req({
                "officer_id": "PNO-7001",
                "password": "StrongPassword!123",
                "station_id": "STN-BHABHUA",  # ignored!
            }))
            self.assertTrue(login_ok["success"])
            self.assertEqual(login_ok["station"]["id"], "STN-MOHANIA")
            token = login_ok["token"]
            verified = srv.verify_police_token(token)
            self.assertIsNotNone(verified)
            self.assertEqual(verified["station_id"], "STN-MOHANIA")

            # 4. Optional TOTP enforcement
            ok_totp, totp_secret, _ = db.set_officer_totp("PNO-7001", enable=True)
            self.assertTrue(ok_totp)
            no_totp = await srv.police_official_auth(Req({"officer_id": "PNO-7001", "password": "StrongPassword!123"}))
            self.assertEqual(no_totp.status_code, 401)
            valid_totp = pyotp.TOTP(totp_secret).now()
            with_totp = await srv.police_official_auth(Req({
                "officer_id": "PNO-7001",
                "password": "StrongPassword!123",
                "totp_code": valid_totp,
            }))
            self.assertTrue(with_totp["success"])

            # 5. Revocation immediately invalidates existing token
            db.revoke_officer("PNO-7001")
            self.assertIsNone(srv.verify_police_token(with_totp["token"]))

            # 6. Rate limiting (5 failures / 15 min per IP + officer)
            for _ in range(5):
                r = await srv.police_official_auth(Req({"officer_id": "PNO-9999", "password": "wrong"}, ip="10.10.0.99"))
                self.assertEqual(r.status_code, 401)
            locked = await srv.police_official_auth(Req({"officer_id": "PNO-9999", "password": "wrong"}, ip="10.10.0.99"))
            self.assertEqual(locked.status_code, 429)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
