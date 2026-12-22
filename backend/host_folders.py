"""Read-only directory picker for local Docker installations."""
import json
import os
from pathlib import PurePosixPath

import docker


def valid(path):
    return (path.startswith("/") and not path.startswith("//") and path != "/"
            and str(PurePosixPath(path)) == path and len(path) <= 4096
            and all(not part.startswith(".") for part in path.split("/"))
            and "$" not in path and path.isprintable() and path == path.strip())


BLOCKED = ("/etc", "/root", "/dev", "/proc", "/sys", "/run", "/boot", "/usr",
           "/bin", "/lib", "/lib64", "/sbin", "/var/lib/docker", "/var/run", "/var/lib/containerd")


def allowed_path(path):
    return valid(path) and not any(path == d or path.startswith(d + "/") for d in BLOCKED)


def roots(engine):
    # Default entry points, custom disks and existing Docker data directories.
    places = ["/opt", "/home", "/srv", "/mnt", "/data", "/media", "/var/www"]
    extra = os.getenv("LYDECK_FOLDER_ROOTS", "").split(":")
    shortcuts = set()
    for item in engine.api.containers(all=True):
        for mount in item.get("Mounts", []):
            src = mount.get("Source", "")
            if mount.get("Type") != "bind" or not allowed_path(src):
                continue
            folders = PurePosixPath(src).parents
            for parent in folders:
                if parent.name.casefold() in ("docker", "containers", "appdata"):
                    shortcuts.add(str(parent))
                    break
            top = "/" + src.split("/")[1]
            if top not in ("/tmp", "/var"):
                shortcuts.add(top)
            elif len(folders) >= 3 and str(folders[-3]) not in ("/var/lib", "/var/log"):
                shortcuts.add(str(folders[-3]))
    entries = extra + places + sorted(shortcuts)
    return list(dict.fromkeys(p for p in entries if allowed_path(p)))


# Pass only relative components as JSON. Never resolve a user-supplied bind source.
PROBE = """
import json, os, sys
flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
fd = os.open('/probe', flags)
for name in json.loads(sys.argv[1]):
    child = os.open(name, flags, dir_fd=fd)
    os.close(fd)
    fd = child
names = []
with os.scandir(fd) as entries:
    for item in entries:
        if not item.name.startswith('.') and item.is_dir(follow_symlinks=False):
            names.append(item.name)
            if len(names) > 2000:
                break
print(json.dumps(names))
"""


def browse(engine, root, path):
    from self_update import find_self_container
    allowed = roots(engine)
    if not root and not path:
        return dict(folders=allowed)
    if root not in allowed or not allowed_path(path) or not PurePosixPath(path).is_relative_to(root):
        raise ValueError
    parts = PurePosixPath(path).relative_to(root).parts
    panel = find_self_container(engine)
    output = engine.containers.run(
        panel.attrs["Image"], ["-I", "-c", PROBE, json.dumps(parts)],
        entrypoint=["python"], remove=True, network_mode="none", read_only=True,
        mem_limit="96m", cap_drop=["ALL"], security_opt=["no-new-privileges"],
        mounts=[docker.types.Mount("/probe", root, type="bind", read_only=True)])
    names = json.loads(output)
    return dict(folders=sorted([name for name in names[:2000] if allowed_path(path + "/" + name)],
                               key=str.casefold), truncated=len(names) > 2000)
