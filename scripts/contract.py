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
    def call(self,tool,**args):
        return self.request("tools/call",dict(name=tool,arguments=args))
    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        assert self.proc.returncode==0
    def __enter__(self): return self
    def __exit__(self,*args): self.close()

def ok(client,tool,**kw):
    result=client.call(tool,**kw)
    assert result.get("isError") is not True,tool
    return result["structuredContent"]

def reject(client,tool,**kw):
    assert client.call(tool,**kw)["isError"],tool

def compare(binary):
    with tempfile.TemporaryDirectory() as tmp:
        records=[]
        for cmd in [[".venv/bin/python","server.py"],[binary]]:
            with Client(cmd,Path(tmp)) as c:
                assert c.info["serverInfo"]["name"]=="qemu-lab" and len(c.tools)==18
                c.tools["guest_exec"]["inputSchema"]["properties"].pop("output_limit_bytes",None)
                for spec in c.tools.values():
                    for field in ["inputSchema","outputSchema"]:
                        spec[field].pop("$schema",None)
                empty=ok(c,"snapshot_list")
                errors=[c.call("guest_exec",command=v) for v in ["","\0"," "*10]]
                assert all(r["isError"] for r in errors)
                records.append(dict(schemas=c.tools,empty=empty,errors=errors))
        Path("reports/contract.json").write_text(json.dumps(records,indent=2,ensure_ascii=False))
        assert records[0]==records[1], [k for k in records[0] if records[0][k]!=records[1][k]]
        print("18 schemas, defaults, empty list and invalid commands OK")
if __name__=="__main__":
    import sys
    compare(sys.argv[1])
