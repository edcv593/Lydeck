"""Linux host socket-activated inventory. No client arguments or commands."""
import json
import re
import subprocess
from pathlib import Path


def parse(text, owner):
    records = []
    for line in text.splitlines():
        fields = line.split(None, 6)
        if len(fields) < 6 or fields[0] not in ("tcp", "udp"):
            raise ValueError("incomplete listener inventory")
        address, port = fields[4].rsplit(":", 1)
        address = address.split("%")[0].strip("[]")
        match = re.search(r'\("([^"]+)",pid=(\d+)', fields[6] if len(fields)>6 else "")
        process, pid = match.groups() if match else ("", "")
        records.append(dict(proto=fields[0], address=address if address!="*" else "",
                            public=int(port), process=process, pid=pid, cid=owner(pid) if pid else ""))
    return records


def container_id(pid):
    try:
        text = Path("/proc", pid, "cgroup").read_text()
        match = re.search(r"(?:/docker/|docker-)([a-f0-9]{64})(?:\.scope|/|$)", text, re.M)
        return match[1] if match else ""
    except OSError:
        return ""


if __name__ == "__main__":
    output = subprocess.check_output(["/usr/bin/ss","-H","-lntup"],timeout=4).decode(errors="replace")
    print(json.dumps({"listeners":parse(output,container_id)}))
