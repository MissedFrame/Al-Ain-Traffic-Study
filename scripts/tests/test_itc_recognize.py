"""Exercise the PowerShell workflow with isolated, model-free stage stand-ins."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SHELL = shutil.which("pwsh") or shutil.which("powershell")
SCRIPTS = Path(__file__).resolve().parents[1]
STAGES = ("itc-video-tracks.py", "itc-predict.py", "itc-commercial.py", "itc-chassis.py", "itc-report.py")
ENVIRONMENTS = ("vision-openvino/.venv", ".toolchain/uvh26/.venv", "backend/.venv")


@unittest.skipUnless(sys.platform == "win32" and SHELL, "Windows source launcher")
class RecognitionLauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ITC check ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.launcher = self.root / "scripts/itc-recognize.ps1"
        self.video = self.root / "source [1].mp4"
        self.output = self.root / "new folder"
        self.video.touch()
        for item in (*("scripts/" + f for f in STAGES), *(v + "/pyvenv.cfg" for v in ENVIRONMENTS),
                     ".toolchain/itc-vision/axle.pt", ".toolchain/itc-vision/siglip2/model.safetensors",
                     ".toolchain/itc-vision/qwen/model.safetensors"):
            target = self.root / item
            target.parent.mkdir(exist_ok=True, parents=True)
            target.touch()
        # Run the real launcher, pointing only its interpreter at this test's CPython.
        text = (SCRIPTS / self.launcher.name).read_text(encoding="utf-8")
        python = r"Join-Path $root '.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'"
        self.assertIn(python, text)
        self.launcher.write_text(text.replace(python, "'" + sys.executable.replace("'", "''") + "'"),
                                 encoding="utf-8-sig")
        (self.root / "scripts/run-python.py").write_text(
            """import sys, os, json
from pathlib import Path
assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
assert os.environ['HF_HUB_OFFLINE']=='1' and os.environ['YOLO_AUTOINSTALL']=='False'
assert sys.argv[1]=='--venv' and sys.argv[3]=='--'
root=Path(__file__).resolve().parents[1]
step=Path(sys.argv[4]).name
with (root/'log').open('a') as log:
    print(json.dumps([Path(sys.argv[2]).relative_to(root).as_posix(), step, *sys.argv[5:]]), file=log)
if (root/'fail').exists() and step=='itc-predict.py':sys.exit(3)
if step=='itc-video-tracks.py':Path(sys.argv[8]).mkdir()
if step=='itc-report.py':(Path(sys.argv[6])/'review.html').touch()
""", encoding="utf-8")

    def run_launcher(self, *extra):
        return subprocess.run([SHELL, "-NoProfile", "-NonInteractive", "-File", str(self.launcher),
                               "-Video", str(self.video), "-Output", str(self.output), *extra],
                              capture_output=True, timeout=40, cwd=self.root)

    def calls(self):
        return [json.loads(line) for line in (self.root / "log").read_text().splitlines()]

    def test_order_environments_and_new_output_only(self):
        result = self.run_launcher("-PreferSide")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.output / "review.html").exists())
        calls = self.calls()
        self.assertEqual([x[1] for x in calls], list(STAGES))
        self.assertEqual([x[0] for x in calls], [ENVIRONMENTS[i] for i in (0, 1, 1, 1, 2)])
        self.assertEqual(calls[0][2:], ["--video", str(self.video), "--output", str(self.output),
                                        "--line", "0.03", "0.5", "0.97", "0.5", "--prefer-side"])
        for row in calls[1:]:
            self.assertEqual(row[2:], ["--input", str(self.output)])
        self.assertNotEqual(self.run_launcher().returncode, 0)
        self.assertEqual(self.calls(), calls)

    def test_failure_stops_before_reporting(self):
        (self.root / "fail").touch()
        self.assertNotEqual(self.run_launcher().returncode, 0)
        self.assertEqual([x[1] for x in self.calls()], list(STAGES[:2]))
        self.assertFalse((self.output / "review.html").exists())

    def test_missing_files_require_deliberate_setup(self):
        (self.root / ".toolchain/itc-vision/axle.pt").unlink()
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"setup-itc-vision.py", result.stderr)
        self.assertFalse((self.root / "log").exists())
