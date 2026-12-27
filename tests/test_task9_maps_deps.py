import os
import re
import unittest


class Task9MapsDepsTests(unittest.TestCase):
    def test_vendored_leaflet_and_osm_tiles_no_cdn(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(os.path.exists(os.path.join(repo_dir, "vendor/leaflet/leaflet.css")))
        self.assertTrue(os.path.exists(os.path.join(repo_dir, "vendor/leaflet/leaflet.js")))

        with open(os.path.join(repo_dir, "dashboard.html"), "r", encoding="utf-8") as f:
            dash = f.read()
        self.assertNotIn("unpkg.com", dash)
        self.assertNotIn("fonts.googleapis.com", dash)
        self.assertNotIn("google.com/vt/lyrs", dash)
        self.assertIn("/vendor/leaflet/leaflet.css", dash)
        self.assertIn("/vendor/leaflet/leaflet.js", dash)
        self.assertIn("tile.openstreetmap.org", dash)
        self.assertIn("Open in Google Maps", dash)

        with open(os.path.join(repo_dir, "target_web.html"), "r", encoding="utf-8") as f:
            tw = f.read()
        self.assertNotIn("unpkg.com", tw)
        self.assertNotIn("fonts.googleapis.com", tw)

    def test_pinned_requirements_and_ci_workflow(self):
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo_dir, "requirements.txt"), "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        self.assertTrue(len(lines) >= 7)
        for ln in lines:
            self.assertRegex(ln, r"==", f"Dependency not pinned with == : {ln}")
        self.assertTrue(any(ln.startswith("pip-audit==") for ln in lines))

        ci_path = os.path.join(repo_dir, ".github/workflows/ci.yml")
        self.assertTrue(os.path.exists(ci_path))
        with open(ci_path, "r", encoding="utf-8") as f:
            ci = f.read()
        self.assertIn("pip-audit", ci)
        self.assertIn("unittest", ci)
        self.assertIn("dotnet publish", ci)


if __name__ == "__main__":
    unittest.main()
