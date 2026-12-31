"""Run only inside the CI panel, using a fresh, disposable config volume."""
import subprocess
import docker
import yaml
import store_smart

engine = docker.from_env()
doc = {"services":{"probe":{"image":"center-smoke","user":"1234:1234","network_mode":"none",
        "volumes":[{"type":"volume","source":"seed","target":"/tmp/check.ini",
                    "volume":{"subpath":"config","nocopy":True}}]}},
       "volumes":{"seed":{"external":True}}}
store_smart.initialize(engine,doc,{"seed":(b"hello",[1234,1234])},"ci-config-probe")
command = ["docker","compose","-p","lydeck-seed-check","-f","-"]
try:
    subprocess.run(command+["run","--rm","--no-deps","probe","python","-c",
        "from pathlib import Path;p=Path('/tmp/check.ini');assert p.read_text()=='hello';p.write_text('updated')"],
        input=yaml.safe_dump(doc),text=True,check=True,timeout=60)
finally:
    engine.volumes.get(doc["volumes"]["seed"]["name"]).remove()
    engine.close()
