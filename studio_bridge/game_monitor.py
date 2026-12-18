"""Per-job telemetry and one isolated retry for the opt-in game worker."""
import json
import os
from pathlib import Path
import tempfile
import time
import uuid

TRACE = "_PW_GAME_TRACE"
STAGES = ("visibility", "exp040", "router", "core", "uv", "bake", "graft")


def stage(name, **fields):
    # A worker may crash in native code before it can return a Python report.
    # This file is private to the attempt and shared with its geometry subprocess.
    path = os.environ.get(TRACE)
    if path:
        with open(path, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(dict(stage=name, at=time.monotonic(), **fields)) + "\n")


def failure(code):
    stage(None, failure=code)


class Attempt:
    def __init__(self, path, retry):
        self.path = path
        self.retry = retry
        self.started = self.since = time.monotonic()
        self.current = "setup"
        self.offset = 0
        self.peak = 0
        self.seconds = dict.fromkeys(STAGES)
        self.fields = {}

    def update(self):
        if not self.path.exists():
            return
        with self.path.open("rb") as fp:
            fp.seek(self.offset)
            for line in fp:
                if not line.endswith(b"\n"):
                    break
                event = json.loads(line)
                self.offset += len(line)
                name, at = event.pop("stage"), event.pop("at")
                if name is not None:
                    self.advance(name, at)
                for key, value in event.items():
                    self.fields.setdefault(key, value)

    def advance(self, name, now):
        if self.current in self.seconds:
            self.seconds[self.current] = (self.seconds[self.current] or 0) + now - self.since
        self.current, self.since = name, now

    def finish(self, error):
        self.update()
        now = time.monotonic()
        failed = self.current if error else None
        self.advance("done", now)
        times = {k: round(v, 4) if v is not None else None for k, v in self.seconds.items()}
        times["total"] = round(now - self.started, 4)
        return dict(**self.fields, failedStage=failed, error=error, seconds=times,
                    peakRssMiB=round(self.peak / 2**20, 2))


def publish(report, source, output):
    # Only complete results leave the private directory. Keep the existing extraFiles contract.
    moved = {}
    try:
        for key, path in report.get("extraFiles", {}).items():
            fd, name = tempfile.mkstemp(suffix=Path(path).suffix)
            os.close(fd)
            moved[key] = name
            os.chmod(path, 0o600)
            os.replace(path, name)
        # Atomic replacement inherits the candidate mode, not the mkstemp destination.
        source.chmod(0o600)
        os.replace(source, output)
    except BaseException:
        for name in moved.values():
            Path(name).unlink(missing_ok=True)
        raise
    if moved:
        report["extraFiles"] = moved


def run(guard, source, output, params):
    start = time.monotonic()
    strict = os.getenv("PW_GAME_GEOMETRY_STRICT") == "1"
    attempts = []
    def parameter(key, default):
        value = params.get(key, default)
        return value if type(value) is int else None

    event = dict(event="game_prep", runId=uuid.uuid4().hex, strict=strict,
                 targetTris=parameter("targetTris", 20000), textureSize=parameter("textureSize", 2048),
                 attempts=attempts, outcome="error")
    try:
        for retry in (False, True):
            with tempfile.TemporaryDirectory(prefix="game-job-", dir=output.parent) as tmp:
                candidate = Path(tmp)/"candidate.glb"
                attempt = Attempt(Path(tmp)/"events", retry)
                try:
                    report = guard("game_prep", source, candidate, params, attempt=attempt)
                except Exception as exc:
                    # No exception text, URLs, file names or model data in the log.
                    entry = attempt.finish(type(exc).__name__)
                    attempts.append(entry)
                    if retry or entry.get("admission") == "fallback" or (
                            entry.get("admission") != "passed" and entry["failedStage"] != "filter"):
                        raise
                    reason = entry["failedStage"] + ":" + entry.get("failure", entry["error"])
                    event["reason"] = reason
                    if strict:
                        raise RuntimeError(f"game_prep strict {reason}: {exc}") from exc
                    continue
                attempts.append(attempt.finish(None))
                publish(report, candidate, output)
                event["outcome"] = "success"
                return report
    finally:
        if event["outcome"] == "error":
            output.unlink(missing_ok=True)
        first = attempts[0] if attempts else {}
        event["admission"] = first.get("admission", "fallback")
        event["fallback"] = len(attempts) > 1 or first.get("admission") == "fallback"
        event.setdefault("reason", first.get("reason") or first.get("error"))
        event["route"] = "legacy" if event["fallback"] else first.get("assembledRoute", first.get("route"))
        event["peakRssMiB"] = max((a["peakRssMiB"] for a in attempts), default=0)
        event["totalSec"] = round(time.monotonic() - start, 4)
        try:
            print(json.dumps(event, separators=(",", ":"), allow_nan=False), flush=True)
        except OSError:
            pass  # The worker must still return its result if stdout closes.
