"""Run with PYTHONPATH set to the worker root. No models or native libraries needed."""
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio_bridge import game_monitor as monitor


class GameMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source.glb"
        self.source.write_bytes(b"input")
        self.output = self.root / "result.glb"
        self.output.touch()
        self.log = io.StringIO()
        self.calls = []

    def run_job(self, strict=False, skip=False, fail_legacy=False):
        def guard(operation, original, candidate, params, *, attempt):
            self.calls.append(candidate.parent)
            self.assertEqual(original.read_bytes(), b"input")
            self.assertFalse(candidate.exists())
            with patch.dict(os.environ, {monitor.TRACE: str(attempt.path)}):
                if not attempt.retry and not skip:
                    monitor.stage("core", admission="passed", route="B")
                    candidate.write_bytes(b"partial")
                    (candidate.parent / "cache").touch()
                    raise RuntimeError("private model name")
                if skip:
                    monitor.stage("legacy", admission="fallback", reason="skin", route="legacy")
                if fail_legacy:
                    raise ValueError("legacy error")
                self.assertFalse(self.calls[0].exists())
                monitor.stage("legacy", route="legacy")
                candidate.write_bytes(b"complete")
                preview = candidate.parent / "preview.png"
                preview.write_bytes(b"preview")
                return {"extraFiles": {"preview.png": str(preview)}}

        with patch.dict(os.environ, {"PW_GAME_GEOMETRY_STRICT": str(int(strict))}), redirect_stdout(self.log):
            return monitor.run(guard, self.source, self.output, {"targetTris": 15000, "strict": not strict})

    def test_isolated_retry_and_extras(self):
        report = self.run_job()
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(*self.calls)
        self.assertTrue(all(not path.exists() for path in self.calls))
        self.assertEqual(self.output.read_bytes(), b"complete")
        self.assertEqual(Path(report["extraFiles"]["preview.png"]).read_bytes(), b"preview")
        if os.name == "posix":
            for path in (self.output, Path(report["extraFiles"]["preview.png"])):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private model name", self.log.getvalue())
        event = json.loads(self.log.getvalue())
        self.assertEqual(event["route"], "legacy")
        self.assertEqual(event["attempts"][0]["route"], "B")
        self.assertEqual(event["reason"], "core:RuntimeError")
        self.assertIsNone(event["attempts"][0]["seconds"]["graft"])

    def test_strict_no_partial_result(self):
        with self.assertRaisesRegex(RuntimeError, "strict core"):
            self.run_job(strict=True)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.output.exists())
        self.assertFalse(json.loads(self.log.getvalue())["fallback"])

    def test_no_retry_loop(self):
        for skip in [False, True]:
            with self.subTest(skip=skip):
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, "legacy error"):
                    self.run_job(skip=skip, fail_legacy=True)
                self.assertFalse(self.output.exists())
                self.assertEqual(len(self.calls), 1 if skip else 2)


if __name__ == "__main__":
    unittest.main()
