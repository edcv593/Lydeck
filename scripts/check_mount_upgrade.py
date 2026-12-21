"""Exercise the takeover create path on the CI Docker engine."""
from pathlib import Path
from tempfile import TemporaryDirectory

import os
import docker
import project_backups as backups
import takeover


def run(engine, root, custom):
    for folder in ("config", "media", "data"):
        (root / folder).mkdir(exist_ok=True)
    binds = [f"{root}/config:/config", f"{root}/config:/logo", f"{root}/media:/media"]
    old = engine.containers.run("mounts-before", ["sleep","120"], volumes=binds, detach=True)
    containers = [old]
    try:
        old.reload()
        image = engine.images.get("mounts-after")
        paths = {"/data":str(root / "data")} if custom else {}
        assert takeover.volume_changes(old,image)["removed"] == ["/logo"]
        for iteration in range(2):
            cfg = takeover.config(old.attrs, image.id)
            allowed = takeover.prepare_volumes(old, image, cfg, paths if not iteration else {})
            assert set(allowed) == (set() if iteration else {"/data","/logs"})
            old.stop(timeout=1)
            new = engine.containers.get(engine.api.create_container_from_config(cfg)["Id"])
            containers.append(new)
            mismatch = takeover.mount_changes(old.attrs, new.attrs, allowed)
            assert not mismatch, mismatch
            new.start()
            new.reload()
            mismatch = takeover.mount_changes(old.attrs, new.attrs, allowed)
            assert not mismatch, mismatch
            assert new.status == "running"
            if iteration:
                assert new.exec_run(["cat","/logs/marker"]).output == b"ok"
            else:
                assert new.exec_run(["sh","-c","printf ok >/logs/marker"]).exit_code == 0
            old = new
    finally:
        for c in reversed(containers):
            c.remove(force=True, v=True)


def check_backup(engine, root):
    os.environ["BACKUP_HELPER_IMAGE"] = "center-smoke"
    config = root / "settings.ini"
    config.write_text("keep me")
    data = root / "data"
    targets = [
        dict(type="bind", source=str(config), destination="/settings.ini"),
        dict(type="bind", source=str(data), destination="/data", new=True),
    ]
    backups.preflight_mounts(engine, targets)
    assert data.is_dir() and not list(data.iterdir())
    snapshots = root / "snapshots"
    snapshots.mkdir()
    key = backups.write_snapshot(engine, snapshots, targets, None, "", allow_empty=True)
    folder, meta = backups.validated_snapshot(snapshots, key, targets, None, "")
    config.write_text("changed")
    backups.apply_snapshot(engine, folder, meta, None)
    assert config.read_text() == "keep me"
    missing = root / "missing"
    try:
        backups.preflight_mounts(engine,[dict(type="bind",source=str(missing),destination="/config")])
    except backups.MountError as error:
        assert "/config" in str(error) and not missing.exists()
    else:
        raise AssertionError("missing original mount should block upgrade")


if __name__ == "__main__":
    engine = docker.from_env()
    try:
        with TemporaryDirectory() as root:
            check_backup(engine, Path(root))
        for custom in (False, True):
            with TemporaryDirectory() as root:
                run(engine, Path(root), custom)
    finally:
        engine.close()
