#!/usr/bin/env python3
"""Check the notification TLA+ model.

One command, deterministic: TLC 2.19 from tlaplus 1.7.4, one worker, fingerprint
polynomial 1, breadth-first search. The pass config must hold. The other
configs must fail on a named invariant and reproduce the saved trace.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent
JAR_URL = "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
JAR_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
JAR_PATH = ROOT / ".tlc" / "tla2tools.jar"

# Actions that implement the real ledger. BugRetrySend is the deliberate bug
# and must stay unreachable while BrokenRetry is FALSE.
PASS_ACTIONS = (
    "StartSend",
    "HaAccept",
    "HaFail",
    "RecordSent",
    "BeginAction",
    "CommitAction",
    "StartList",
    "FinishList",
    "ResolveMatch",
)

RUNS = (
    {"name": "pass", "config": "Notification.cfg", "expect": "pass"},
    {
        "name": "broken-retry",
        "config": "NotificationBroken.cfg",
        "expect": "fail",
        "invariant": "OneRequestOneDelivery",
        "trace": "traces/broken-retry.txt",
    },
    {
        "name": "duplicate-action",
        "config": "NotificationRace.cfg",
        "expect": "fail",
        "invariant": "AtMostOneActionPerKey",
        "trace": "traces/duplicate-action.txt",
    },
    {
        "name": "tap-before-record",
        "config": "NotificationGap.cfg",
        "expect": "fail",
        "invariant": "TapAfterAcceptIsVisible",
        "trace": "traces/tap-before-record.txt",
    },
    {
        "name": "torn-list",
        "config": "NotificationTear.cfg",
        "expect": "fail",
        "invariant": "ListStatusAgreesWithActions",
        "trace": "traces/torn-list.txt",
    },
    {
        "name": "stale-match",
        "config": "NotificationStale.cfg",
        "expect": "fail",
        "invariant": "AttachedIdWasLatestAtInsert",
        "trace": "traces/stale-match.txt",
    },
)


def ensure_jar() -> None:
    if JAR_PATH.is_file() and hashlib.sha256(JAR_PATH.read_bytes()).hexdigest() == JAR_SHA256:
        return
    JAR_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = JAR_PATH.with_suffix(".jar.tmp")
    last_error: Exception | None = None
    for _ in range(3):
        try:
            urllib.request.urlretrieve(JAR_URL, temporary)
            digest = hashlib.sha256(temporary.read_bytes()).hexdigest()
            if digest != JAR_SHA256:
                raise RuntimeError(f"tla2tools.jar checksum {digest}")
            temporary.replace(JAR_PATH)
            return
        except Exception as exc:  # network or checksum; retry the download
            last_error = exc
    raise SystemExit(f"could not download TLC from {JAR_URL}: {last_error}")


def run_tlc(config: str, *, coverage: bool) -> tuple[int, str]:
    command = [
        "java",
        "-XX:+UseParallelGC",
        "-Xmx2g",
        "-jar",
        str(JAR_PATH),
        "-workers",
        "1",
        "-fp",
        "1",
        "-cleanup",
        "-config",
        config,
        "Notification.tla",
    ]
    if coverage:
        command[-1:-1] = ["-coverage", "1"]
    with tempfile.TemporaryDirectory(prefix="tlc-notification-") as metadir:
        command[9:9] = ["-metadir", metadir]
        completed = subprocess.run(
            command,
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    return completed.returncode, completed.stdout


def extract_trace(output: str) -> str:
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("Error:")), None)
    if start is None:
        return ""
    kept: list[str] = []
    for line in lines[start:]:
        if (
            line.startswith("Finished")
            or line.startswith("Progress")
            or "states generated" in line
        ):
            break
        kept.append(line.rstrip())
    return "\n".join(kept).rstrip() + "\n"


def coverage_counts(output: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped.startswith("<") or ":" not in stripped:
            continue
        name = stripped[1:].split(" ", 1)[0]
        tail = stripped.rsplit(":", 1)[-1].strip().replace(",", "")
        if tail.isdigit():
            counts[name] = max(counts.get(name, 0), int(tail))
    return counts


def check_pass(output: str) -> None:
    if "Model checking completed. No error has been found." not in output:
        raise SystemExit("pass config did not report a completed check with no error")
    if "Error:" in output:
        raise SystemExit("pass config printed an error")
    counts = coverage_counts(output)
    missing = [name for name in PASS_ACTIONS if counts.get(name, 0) <= 0]
    if missing:
        raise SystemExit(
            "pass config did not exercise "
            + ", ".join(missing)
            + ". Coverage was: "
            + repr(counts)
        )
    if counts.get("BugRetrySend", 0) != 0:
        raise SystemExit("BugRetrySend ran in the pass config; BrokenRetry must stay FALSE")


def main() -> None:
    accept = "--accept" in sys.argv
    ensure_jar()
    for run in RUNS:
        code, output = run_tlc(run["config"], coverage=run["expect"] == "pass")
        print(f"{run['name']}: tlc exit {code}")
        if run["expect"] == "pass":
            if code != 0:
                sys.stdout.write(output)
                raise SystemExit(f"{run['name']} failed")
            check_pass(output)
            continue
        invariant = str(run["invariant"])
        if code == 0 or f"Invariant {invariant} is violated." not in output:
            sys.stdout.write(output)
            raise SystemExit(f"{run['name']} did not violate {invariant}")
        trace = extract_trace(output)
        path = ROOT / str(run["trace"])
        if accept:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(trace)
            print(f"{run['name']}: wrote {path.relative_to(ROOT)}")
            continue
        if not path.is_file():
            raise SystemExit(f"missing saved trace {path}; rerun with --accept")
        expected = path.read_text()
        if trace != expected:
            sys.stdout.write(trace)
            raise SystemExit(f"{run['name']} trace does not match {path.name}")
        print(f"{run['name']}: trace matches {path.name}")
    print("notification model: ok")


if __name__ == "__main__":
    main()
