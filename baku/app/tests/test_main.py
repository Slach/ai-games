"""Tests for the baku bridge: argument validation and command plumbing.

The real ba and physika are not needed: each test points the bridge at a small
script that reports its argv, working directory and stdin as JSON.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import main

REPORT = """\
import json, os, sys
argv = sys.argv[1:]
report = {"argv": argv, "cwd": os.getcwd(), "stdin": sys.stdin.read()}
if "--python" in argv:
    report["script"] = open(argv[argv.index("--python") + 1]).read()
sys.stdout.write(json.dumps(report))
"""


class BridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.files = root / "files"
        self.files.mkdir()
        (root / "outside.txt").write_text("outside")
        self.cli = root / "fake"
        self.cli.write_text(f"#!{sys.executable}\n" + REPORT)
        self.cli.chmod(0o755)
        for target, value in (("FILES_ROOT", self.files), ("BA_BIN", str(self.cli)),
                              ("PHYSIKA_BIN", str(self.cli))):
            mocked = patch.object(main, target, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.client = TestClient(main.app)

    def script(self, name, body):
        path = self.cli.with_name(name)
        path.write_text(f"#!{sys.executable}\n" + body)
        path.chmod(0o755)
        return str(path)

    def post_ba(self, **body):
        return self.client.post("/ba", json={"session": "shot01", "args": [], **body})

    def post_physika(self, **body):
        return self.client.post("/physika", json={"args": [], **body})

    def test_ba_runs_in_files_with_the_session(self):
        response = self.post_ba(args=["script", "--root", str(self.files), "-"], stdin="return 1")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["exit_code"], 0)
        self.assertEqual(body["stdout"]["argv"],
                         ["--session", "shot01", "script", "--root", str(self.files), "-"])
        self.assertEqual(Path(body["stdout"]["cwd"]), self.files)
        self.assertEqual(body["stdout"]["stdin"], "return 1")
        self.assertEqual(body["stderr"], "")

    def test_physika_runs_in_files_without_a_session(self):
        response = self.post_physika(args=["doctor", "--json"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["stdout"]["argv"], ["doctor", "--json"])
        self.assertEqual(Path(response.json()["stdout"]["cwd"]), self.files)

    def post_blender(self, **body):
        return self.client.post("/blender", json={"script": "print('hi')", "blend": "shot.blend", **body})

    def test_blender_runs_the_script_from_a_file_in_files(self):
        with patch.object(main, "BLENDER_BIN", str(self.cli)):
            response = self.post_blender(args=["--verbose", "2"])
        self.assertEqual(response.status_code, 200, response.text)
        argv = response.json()["stdout"]["argv"]
        self.assertEqual(argv[:2], ["-b", "shot.blend"])
        self.assertEqual(argv[2:4], ["--disable-autoexec", "--python-exit-code"])
        self.assertEqual(argv[4], "1")
        self.assertEqual(argv[5], "--python")
        self.assertEqual(argv[7:], ["--", "--verbose", "2"])
        self.assertEqual(Path(argv[6]).parent, self.files)
        self.assertEqual(response.json()["stdout"]["script"], "print('hi')")
        self.assertEqual(Path(response.json()["stdout"]["cwd"]), self.files)
        # the script file lives only for the run
        self.assertFalse(Path(argv[6]).exists())

    def test_blender_refuses_paths_outside_files(self):
        with patch.object(main, "BLENDER_BIN", str(self.cli)):
            self.assertEqual(self.post_blender(args=["/etc/x"]).status_code, 422)
            self.assertEqual(self.post_blender(blend="/etc/x.blend").status_code, 422)

    def test_blender_removes_the_script_after_a_timeout(self):
        slow = self.script("slow", "import sys, time\nsys.stdout.write('started')\n"
                                  "sys.stdout.flush()\ntime.sleep(30)\n")
        with patch.object(main, "BLENDER_BIN", slow):
            response = self.post_blender(timeout_ms=300)
        self.assertEqual(response.status_code, 504, response.text)
        self.assertEqual(list(self.files.iterdir()), [])

    def test_blender_without_a_blend_file_opens_the_default_scene(self):
        with patch.object(main, "BLENDER_BIN", str(self.cli)):
            response = self.post_blender(blend=None)
        self.assertEqual(response.json()["stdout"]["argv"][:3],
                         ["-b", "--disable-autoexec", "--python-exit-code"])

    def test_session_names_baku_would_refuse(self):
        for session in ("", "-shot", "shot one", "a" * 65, "../shot", "шот"):
            with self.subTest(session=session):
                response = self.client.post("/ba", json={"session": session, "args": []})
                self.assertEqual(response.status_code, 422, response.text)

    def test_arguments_that_move_the_installation_are_refused(self):
        for args in (["update"], ["update", "--check"], ["--runtime-dir", "/tmp/x"],
                     ["script", "--session", "other"], ["--prefix=/x"],
                     ["daemon", "start", "--install-dir", "/x"]):
            with self.subTest(args=args):
                response = self.post_ba(args=args)
                self.assertEqual(response.status_code, 422, response.text)

    def test_paths_outside_files_are_refused(self):
        outside = ("/etc/passwd", "../outside.txt", "sub/../../outside.txt", "/", "/files/../etc")
        for arg in outside:
            for post in (lambda: self.post_ba(args=["render.frame", arg]),
                         lambda: self.post_physika(args=["preview", arg])):
                with self.subTest(arg=arg):
                    self.assertEqual(post().status_code, 422)

    def test_paths_inside_files_pass(self):
        for arg in (str(self.files / "shot.blend"), "shot.blend", "takes/01.png",
                    f"--out={self.files}/frames/", "-"):
            with self.subTest(arg=arg):
                self.assertEqual(self.post_ba(args=["render.frame", arg]).status_code, 200)

    def test_json_arguments_are_left_to_the_cli(self):
        params = '{"path": "/files/sheet.png", "views": [{"lens": 50}]}'
        response = self.post_ba(args=["render.contact_sheet", "--json", params])
        self.assertEqual(response.status_code, 200, response.text)

    def test_exit_code_and_plain_output_travel_back(self):
        fails = self.script("fails", "import sys\nsys.stdout.write('not json\\n')\n"
                                    "sys.stderr.write('boom\\n')\nsys.exit(3)\n")
        with patch.object(main, "BA_BIN", fails):
            response = self.post_ba(args=["script"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["exit_code"], 3)
        self.assertEqual(response.json()["stdout"], "not json\n")
        self.assertEqual(response.json()["stderr"], "boom\n")

    def test_a_timed_out_command_is_killed_and_reported(self):
        slow = self.script("slow", "import sys, time\nsys.stdout.write('started')\n"
                                  "sys.stdout.flush()\ntime.sleep(30)\n")
        with patch.object(main, "BA_BIN", slow):
            response = self.post_ba(args=["script"], timeout_ms=300)
        self.assertEqual(response.status_code, 504, response.text)
        self.assertIn("job.cancel", response.json()["detail"]["fix"])

    def test_timeout_must_be_positive_and_bounded(self):
        for timeout_ms in (0, -1, main.MAX_TIMEOUT_MS + 1):
            with self.subTest(timeout_ms=timeout_ms):
                self.assertEqual(self.post_ba(args=["script"], timeout_ms=timeout_ms).status_code, 422)

    def test_health_reports_the_tool_versions(self):
        versions = self.script("versions", "import sys\nsys.stdout.write('tool ' + sys.argv[1] + '\\n')\n")
        with patch.object(main, "BA_BIN", versions), patch.object(main, "BLENDER_BIN", versions), \
                patch.object(main, "PHYSIKA_PYTHON", versions):
            response = self.client.get("/health")
        self.assertEqual(response.json(), {"ok": True, "ba": "tool --version",
                                           "blender": "tool --version", "physika": "tool -I"})

    def test_health_fails_when_a_tool_does_not_run(self):
        with patch.object(main, "BA_BIN", str(self.cli.with_name("missing"))):
            response = TestClient(main.app, raise_server_exceptions=False).get("/health")
        self.assertEqual(response.status_code, 500)


if __name__ == "__main__":
    unittest.main()
