#!/usr/bin/python3
"""Read-only Docker inspection; write an atomic, unprivileged-agent-readable sample."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def sample(container, proc_root=Path("/proc"), cgroup_root=Path("/sys/fs/cgroup")):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
        raise ValueError("Invalid container name")
    result = subprocess.run(
        ["/usr/bin/docker", "inspect", container], capture_output=True,
        text=True, timeout=10, check=False,
    )
    if result.returncode:
        # A missing container is a down sample; daemon/permission errors must go stale.
        if "No such object" not in result.stderr and "No such container" not in result.stderr:
            raise RuntimeError("Docker inspection failed")
        info = {}
    else:
        info = json.loads(result.stdout)[0]
    state = info.get("State", {})
    data = dict(timestamp=int(time.time()), running=int(state.get("Running", False)),
                healthy=int(state.get("Health", {}).get("Status") == "healthy"),
                restarts=info.get("RestartCount", 0), memory_current=0,
                memory_anon=0, memory_file=0, memory_inactive_file=0,
                memory_working_set=0, oom_kills=0)
    if not data["running"]:
        return data
    pid = int(state["Pid"])
    entry = next(line[3:] for line in (proc_root / str(pid) / "cgroup").read_text().splitlines()
                 if line.startswith("0::"))
    root = cgroup_root.resolve()
    group = (root / entry.lstrip("/")).resolve()
    if not group.is_relative_to(root) or group == root:
        raise ValueError("Invalid container cgroup")
    stats = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
    data.update(memory_current=int((group / "memory.current").read_text()),
                memory_anon=int(stats["anon"]), memory_file=int(stats["file"]),
                memory_inactive_file=int(stats["inactive_file"]),
                oom_kills=int(events["oom_kill"]))
    data["memory_working_set"] = max(0, data["memory_current"] - data["memory_inactive_file"])
    return data


def main():
    data = sample(sys.argv[1])
    destination = Path(sys.argv[2])
    temporary = destination.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(data, output)
            output.write("\n")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
