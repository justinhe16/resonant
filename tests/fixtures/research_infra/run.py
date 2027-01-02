"""A stand-in for the research repo's ``infra/experiments/run.py`` (PER-389), written for the
PER-395 tests; the tests commit it to a local bare repo at that path. It follows the contract
Resonant's tournament scoring relies on, and nothing more:

    python infra/experiments/run.py <experiment dir> [--timeout S] [--out DIR]
                                    [--swarm NAME] [--agent NAME]

It reads ``command``, ``claim``, ``metric`` and ``timeout_s`` from the dir's
``experiment.toml``, runs the command there through the shell (stdout and stderr to log files
in ``--out``), reads the metric from the last ``metric=<number>`` line, writes a results record
``<out>/<id>.json`` (the schema's fields) and prints ``<status>: <metric>=<value> -> <path>``
(relative to the repo root). A failed, timed-out or metric-less run is ``failed`` (exit 1).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
METRIC = re.compile(r"^metric=(\S+)\s*$")


def rel(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def metric_of(text: str) -> float | None:
    value: float | None = None
    for line in text.splitlines():
        m = METRIC.match(line)
        if m is not None:
            try:
                value = float(m.group(1))
            except ValueError:
                continue
    return value if value is not None and math.isfinite(value) else None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dir", type=Path)
    ap.add_argument("--timeout", type=float)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--swarm", default="infra")
    ap.add_argument("--agent", default="unknown")
    a = ap.parse_args(argv)
    exp = a.dir.resolve()
    spec: dict[str, Any] = tomllib.loads((exp / "experiment.toml").read_text())
    out = (a.out or exp / "results").resolve()
    out.mkdir(parents=True, exist_ok=True)
    timeout = float(a.timeout or spec.get("timeout_s") or 3600)
    started = datetime.now(UTC)
    rid = f"{started:%Y%m%dT%H%M%SZ}-{exp.name}-{secrets.token_hex(3)}"
    so, se = out / f"{rid}.stdout.log", out / f"{rid}.stderr.log"
    t0 = time.monotonic()
    with so.open("wb") as fo, se.open("wb") as fe:
        proc = subprocess.Popen(
            str(spec["command"]), shell=True, cwd=exp, stdout=fo, stderr=fe,
            start_new_session=True,
        )  # fmt: skip
        try:
            code: int | None = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = None
    value = metric_of(so.read_text(errors="replace"))
    error = (
        f"timed out after {timeout:g}s" if code is None
        else f"exit code {code}" if code != 0
        else "no `metric=<number>` line on stdout" if value is None
        else None
    )  # fmt: skip
    shown = value if error is None else None
    record: dict[str, Any] = {
        "id": rid,
        "swarm": a.swarm,
        "agent": a.agent,
        "claim": spec["claim"],
        "command": spec["command"],
        "cwd": rel(exp),
        "inputs": [],
        "metric": {"name": spec["metric"], "value": shown},
        "seed": None,
        "started_at": started.isoformat().replace("+00:00", "Z"),
        "duration_s": round(time.monotonic() - t0, 3),
        "status": "ok" if error is None else "failed",
        "artifacts": [rel(so), rel(se)],
        "exit_code": code,
        "error": error,
    }
    path = out / f"{rid}.json"
    path.write_text(json.dumps(record, indent=2) + "\n")
    print(f"{record['status']}: {spec['metric']}={shown} -> {rel(path)}")
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
