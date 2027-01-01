"""Run through docker exec in the CI panel. No external service dependencies."""
import docker
import business_probe as p
from contextlib import closing

with closing(docker.from_env()) as engine:
    ctx=p.context(engine)
    assert ctx, "panel image identity unavailable"
    network=engine.networks.create("lydeck-probe-check",internal=True)
    target=None
    try:
        target=engine.containers.run(ctx[1],["python","-m","http.server","18095"],
            network=network.name,detach=True,ports=None)
        target.reload()
        before=target.attrs["NetworkSettings"]["Networks"]
        assert not set(before).intersection(ctx[2])
        for kind in ("http","tcp"):
            rule=(kind,18095,"/")
            result=p.check(target,{"ok":None},{},None,rule,ctx)
            assert result.get("route")=="隔离助手" and result["ok"], result
        target.reload()
        assert before==target.attrs["NetworkSettings"]["Networks"]
        assert target.attrs["RestartCount"]==0
        assert not engine.containers.list(all=True,filters={"label":p.LABEL+"=1"})
        print("Isolated HTTP and TCP probes passed; target network unchanged")
    finally:
        if target:
            target.remove(force=True)
        network.remove()
