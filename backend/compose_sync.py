"""Synchronize one literal Compose image after LyDeck's successful self-update."""
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile

import yaml


def project(attrs, target):
    config = attrs.get("Config") or {}
    labels = config.get("Labels") or {}
    prefix = "com.docker.compose."
    service = labels.get(prefix + "service", "")
    path = labels.get(prefix + "project.config_files", "")
    work = labels.get(prefix + "project.working_dir", "")
    if not path or "," in path or not work.startswith("/") or not service:
        return
    directory = PurePosixPath(work)
    source = directory / path
    if (source.parent != directory or ".." in source.parts or directory == PurePosixPath("/")
            or work.startswith("//") or source.suffix not in (".yaml", ".yml")):
        return
    old = config.get("Image", "")
    if not is_upgrade(old, target):
        return
    return str(directory), source.name, service, old, target


def is_upgrade(old, target):
    pattern = r"([^@\s]+):v?(\d+)\.(\d+)\.(\d+)"
    a, b = (re.fullmatch(pattern, value) for value in (old, target))
    return bool(a and b and a[1] == b[1] and
                tuple(map(int, a.groups()[1:])) < tuple(map(int, b.groups()[1:])))


def sync_after_upgrade(client, attrs, target):
    plan = project(attrs, target)
    if not plan:
        return
    from docker.types import Mount
    directory, filename, service, old, new = plan
    # Bind only for this short-lived process. A missing source must not be created.
    client.containers.run(
        target, entrypoint=["python3", "-I", "/app/compose_sync.py"],
        command=[filename, service, old, new], remove=True, network_disabled=True,
        read_only=True, security_opt=["no-new-privileges:true"],
        mounts=[Mount("/project", directory, type="bind")],
    )


def render(text, service, old, new):
    """Edit only the selected scalar, retaining quotes, comments and line endings."""
    if not is_upgrade(old, new):
        return
    root = yaml.compose(text, Loader=yaml.SafeLoader)

    def child(node, key):
        if not isinstance(node, yaml.MappingNode) or node.flow_style:
            return
        matches = [v for k, v in node.value if k.value == key]
        if len(matches) == 1:
            return matches[0]

    entry = child(child(root, "services"), service)
    image = child(entry, "image")
    if not isinstance(image, yaml.ScalarNode) or image.value != old:
        return
    start, end = image.start_mark.index, image.end_mark.index
    token = text[start:end]
    if token not in (old, '"' + old + '"', "'" + old + "'"):
        return
    result = text[:start] + token.replace(old, new) + text[end:]
    # Reject aliases, inherited or otherwise shared values that change other keys.
    expected = yaml.safe_load(text)
    services = expected["services"]
    if services[service].get("image") != old:
        return
    services[service] = dict(services[service], image=new)
    if yaml.safe_load(result) != expected:
        return
    return result


def rewrite(path, service, old, new):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 2**20:
        return
    raw = path.read_bytes()
    updated = render(raw.decode("utf-8"), service, old, new)
    if not updated:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(updated.encode("utf-8"))
            f.flush()
            os.fchown(f.fileno(), st.st_uid, st.st_gid)
            os.fchmod(f.fileno(), stat.S_IMODE(st.st_mode) & 0o777)
            os.fsync(f.fileno())
            current = path.lstat()
            if (not os.path.samestat(current, st) or current.st_ctime_ns != st.st_ctime_ns
                    or path.read_bytes() != raw):
                return
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    filename, service, old, new = sys.argv[1:]
    if Path(filename).name != filename or not rewrite(Path("/project") / filename, service, old, new):
        sys.exit("Compose sync skipped: no matching literal image")
