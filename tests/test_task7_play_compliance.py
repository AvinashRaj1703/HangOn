import asyncio
import json
import os
import tempfile
import unittest


class MockRequest:
    def __init__(self, body=None, headers=None, ip="10.70.0.1"):
        self._body = body or {}
        self.headers = headers or {}
        self.client = type("Client", (), {"host": ip})()

    async def json(self):
        return self._body


class Task7PlayComplianceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "test_task7.db")
        os.environ["SAJAG_DB_PATH"] = cls.db_path
        os.environ["SERVER_SECRET"] = "test-strong-secret-key-at-least-32-chars-0123456789"
        os.environ.pop("PILOT_CONTROL_SMS_NUMBER", None)

        import sajag_db
        import server
        cls.sajag_db = sajag_db
        cls.server = server

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("PILOT_CONTROL_SMS_NUMBER", None)
        cls.tmpdir.cleanup()

    def test_app_config_blocks_112_and_never_hardcodes_9431822987(self):
        srv = self.server
        cfg = asyncio.run(srv.get_citizen_app_config())
        self.assertEqual(cfg["app_name"], "Sajag SOS")
        self.assertEqual(cfg["pilot_sms_number"], "")

        os.environ["PILOT_CONTROL_SMS_NUMBER"] = "112"
        cfg_112 = asyncio.run(srv.get_citizen_app_config())
        self.assertEqual(cfg_112["pilot_sms_number"], "")

        os.environ["PILOT_CONTROL_SMS_NUMBER"] = "+919000012345"
        cfg_ok = asyncio.run(srv.get_citizen_app_config())
        self.assertEqual(cfg_ok["pilot_sms_number"], "+919000012345")

        priv_resp = asyncio.run(srv.privacy_policy_page())
        self.assertIn("Sajag SOS", priv_resp.body.decode("utf-8"))
        self.assertIn("गोपनीयता नीति", priv_resp.body.decode("utf-8"))

    def test_citizen_account_deletion_removes_pii_and_invalidates_jwt(self):
        srv = self.server
        db = self.sajag_db
        cit = db.upsert_citizen_profile(
            name="Delete Me",
            phone="9876545000",
            email="del@example.com",
            resident_station_id="STN-BHABHUA",
            device_id="DEV-DEL-1",
            verified_channel="phone",
            verified_dest="9876545000",
        )
        tok = db.issue_citizen_jwt(cit["citizen_id"], "DEV-DEL-1", srv.SERVER_SECRET)
        inc = db.create_incident(
            target_id="SOS-DEL1",
            citizen_id=cit["citizen_id"],
            citizen_name="Delete Me",
            citizen_phone="9876545000",
            nearest_station_id="STN-BHABHUA",
            resident_station_id="STN-BHABHUA",
        )

        del_res = asyncio.run(
            srv.delete_citizen_account_endpoint(
                MockRequest(headers={"authorization": f"Bearer {tok}", "x-device-id": "DEV-DEL-1"})
            )
        )
        self.assertTrue(del_res["success"])
        self.assertIsNone(db.get_citizen(cit["citizen_id"]))
        self.assertIsNone(db.verify_citizen_jwt(tok, srv.SERVER_SECRET, expected_device_id="DEV-DEL-1"))
        anonymized = db.get_incident(inc["incident_id"])
        self.assertEqual(anonymized["citizen_name"], "[DELETED]")
        self.assertEqual(anonymized["citizen_phone"], "")

    def test_android_manifest_security_and_clean_play_assets(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo_dir, "android/app/src/main/AndroidManifest.xml"), "r", encoding="utf-8") as f:
            manifest = f.read()
        self.assertIn('android:allowBackup="false"', manifest)
        self.assertNotIn("android.permission.SEND_SMS", manifest)
        self.assertNotIn("android.permission.READ_PHONE_STATE", manifest)
        self.assertIn('foregroundServiceType="location|microphone|camera|dataSync"', manifest)

        with open(os.path.join(repo_dir, "android/app/src/sideload/AndroidManifest.xml"), "r", encoding="utf-8") as f:
            sideload_manifest = f.read()
        self.assertIn("SEND_SMS", sideload_manifest)

        with open(os.path.join(repo_dir, "android/app/src/main/res/values/strings.xml"), "r", encoding="utf-8") as f:
            strings_xml = f.read()
        self.assertIn("Sajag SOS", strings_xml)
        self.assertNotIn("112", strings_xml)
        self.assertNotIn("Police", strings_xml)

        for rel in (
            "target_web.html",
            "android/app/src/main/assets/target_web.html",
            "android/app/src/main/java/com/sos112/system/MainActivity.java",
            "android/app/src/main/java/com/sos112/system/SosForegroundService.java",
        ):
            with open(os.path.join(repo_dir, rel), "r", encoding="utf-8") as f:
                txt = f.read()
            self.assertNotIn("9431822987", txt, f"Hardcoded number found in {rel}")
            self.assertNotIn("sms:112", txt, f"sms:112 found in {rel}")
            self.assertNotIn("Calculator", txt, f"Calculator disguise found in {rel}")


if __name__ == "__main__":
    unittest.main()
