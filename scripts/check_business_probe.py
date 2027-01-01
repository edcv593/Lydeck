"""Run through docker exec in the CI panel. No external service dependencies."""
import docker
import business_probe as p
import business_ports
from contextlib import closing

with closing(docker.from_env()) as engine:
    ctx=p.context(engine)
    assert ctx, "panel image identity unavailable"
    network=engine.networks.create("lydeck-probe-check",internal=True)
    target=None
    try:
        target=engine.containers.run(ctx[1],["python","-c",
            "import socket,http.server; u=socket.socket(type=socket.SOCK_DGRAM); "
            "u.bind(('0.0.0.0',18095)); http.server.HTTPServer(('',18095),http.server.SimpleHTTPRequestHandler).serve_forever()"],
            network=network.name,detach=True,ports=None)
        target.reload()
        before=target.attrs["NetworkSettings"]["Networks"]
        assert not set(before).intersection(ctx[2])
        for kind in ("http","tcp"):
            rule=(kind,18095,"/")
            result=p.check(target,{"ok":None},{},None,rule,ctx)
            assert result.get("route")=="隔离助手" and result["ok"], result
        wanted={"tcp/18095","udp/18095","udp/18096"}
        assert business_ports.read(ctx,"container:"+target.id,wanted)=={"tcp/18095","udp/18095"}
        host=business_ports.read(ctx,"host",{"tcp/18090","udp/18090"})
        assert host is not None
        print("TCP and UDP binding checks passed; host helper completed")
        assert len(ctx[3]) == 4 and all(x and min(x)>0 for x in ctx[3]), ctx[3]
        target.reload()
        assert before==target.attrs["NetworkSettings"]["Networks"]
        assert target.attrs["RestartCount"]==0
        assert not engine.containers.list(all=True,filters={"label":p.LABEL+"=1"})
        print("Isolated HTTP and TCP probes passed; target network unchanged")
    finally:
        if target:
            target.remove(force=True)
        network.remove()
