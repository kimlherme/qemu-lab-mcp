"""Read only the public protocol on synthetic lab homes."""
import json, os, subprocess, tempfile, time
from pathlib import Path

class Client:
    def __init__(self, cmd, home):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            env=dict(os.environ, QEMU_LAB_HOME=str(home), XDG_RUNTIME_DIR=str(home / "runtime")), text=True)
        self.id = 0
        self.info = self.request("initialize",dict(protocolVersion="2025-11-25",capabilities={},clientInfo=dict(name="lab-test",version="1")))
        self.send(dict(method="notifications/initialized"))
        self.tools = {t["name"]:t for t in self.request("tools/list",{})["tools"]}
    def send(self, msg):
        self.proc.stdin.write(json.dumps(dict(jsonrpc="2.0",**msg))+"\n")
        self.proc.stdin.flush()
    def request(self, method, params):
        self.id += 1
        self.send(dict(method=method,id=self.id,params=params))
        while line:=self.proc.stdout.readline():
            msg=json.loads(line)
            if msg.get("id")==self.id:
                if "error" in msg: raise RuntimeError(msg["error"])
                return msg["result"]
        raise RuntimeError("unexpected EOF")
    def call(self,name,**args):
        return self.request("tools/call",dict(name=name,arguments=args))
    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        assert self.proc.returncode==0
    def __enter__(self): return self
    def __exit__(self,*args): self.close()

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp, Client([".venv/bin/python","server.py"],Path(tmp)) as c:
        print(json.dumps([c.tools["guest_exec"],c.tools["snapshot_list"],c.call("snapshot_list"),c.call("guest_exec",command="")],ensure_ascii=False))
        Path("src/mcp/tools.json").write_text(json.dumps(list(c.tools.values()),ensure_ascii=False,indent=2)+"\n")
