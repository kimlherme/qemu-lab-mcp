"""Smoke test the installed commands without making any VM changes."""
import sys,os,tomllib
from pathlib import Path
from contract import Client,ok
def check(cmd,home):
    with Client(cmd,home) as c:
        assert len(c.tools)==18
        v=ok(c,"lab_status")
        print(c.info["serverInfo"]["name"],c.info["serverInfo"]["version"],len(c.tools),v["state"],v["libvirt_connected"],v["blockers"])
        assert v["vm"]=="ubuntu-lab" and v["libvirt_connected"]
        if len(cmd)==1 and not (home/"vm/system.qcow2").is_file() and v["state"]!="not-provisioned":
            assert any("system.qcow2" in s for s in v["blockers"])
        return set(c.tools)
if __name__=="__main__":
    project=Path(__file__).resolve().parents[1]
    cfg=tomllib.loads((Path.home()/".codex/config.toml").read_text())["mcp_servers"]["qemu-lab"]
    os.environ.update(cfg.get("env",{}))
    home=Path(os.environ.get("QEMU_LAB_HOME",Path.home()/".local/share/qemu-lab"))
    assert not (home/"transaction.json").exists()
    rust=[str(Path(sys.argv[1]).resolve())]
    previous=[str(project/".venv/bin/python"),str(project/"server.py")]
    assert check(rust,home)==check(previous,home)==check(rust,home)
