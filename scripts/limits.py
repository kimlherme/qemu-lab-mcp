"""Negative cases with sparse files and a disposable SSH server."""
from bench import Lab,command
from contract import Client,ok,reject
from disks import fixture,run
import asyncio,asyncssh,tempfile,os,sys,subprocess
from pathlib import Path
GIB=1<<30

def extend(p,n):
    with p.open("wb") as f:f.truncate(n)

def transfers(home,remote,binary):
    (home/"ssh").mkdir()
    key=home/"ssh/id_ed25519"
    subprocess.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",str(key)],check=True)
    Lab.authorized=asyncssh.read_public_key(str(key)+".pub")
    with Client([binary],home) as c:
        assert ok(c,"lab_start")["ssh_ready"]
        assert ok(c,"lab_start")["status"]=="already-running"
        a=home/"imports/a"
        b=home/"exports/b"
        b.write_bytes(b"old")
        a.symlink_to(b)
        reject(c,"guest_upload",filename="a",destination="/file")
        a.unlink()
        for path in ("relative","/a\nb","/a\rb","/a\0b","/"+"z"*2048):
            reject(c,"guest_download",filename="b",source=path)
        extend(a,8*GIB+1)
        reject(c,"guest_upload",filename="a",destination="/file")
        extend(remote/"file",8*GIB+1)
        reject(c,"guest_download",filename="b",source="/file")
        assert b.read_bytes()==b"old"
        extend(a,8*GIB)
        other=home/"imports/other"
        extend(other,8*GIB)
        reject(c,"guest_upload",filename="a",destination="/file")
        extend(remote/"file",64)
        reject(c,"guest_download",filename="b",source="/file")
        assert b.read_bytes()==b"old" and not any((home/"tmp").iterdir())
        assert not any(remote.glob("*.part"))
    print("SSH ready, path restrictions, symlinks, per-file and aggregate limits OK")

def edge_cases(home,driver):
    root,data=fixture(home)
    os.environ["LAB_SIMULATE_STUCK"]="1"
    xml=Path(os.environ["LAB_TEST_DOMAIN"])
    original=xml.read_text()
    with Client([driver],home) as c:
        reject(c,"guest_exec",command="ok")
        ok(c,"lab_start",wait_for_ssh=False)
        assert ok(c,"lab_shutdown",timeout_seconds=-1)["status"]=="timeout"
        ok(c,"lab_force_stop")
        ok(c,"disk_create",name="one",size_gib=32)
        reject(c,"disk_create",name="two",size_gib=32)
        ok(c,"disk_delete",name="one")
    del os.environ["LAB_SIMULATE_STUCK"]
    xml.write_text(original.replace("vda","vdz"))
    with Client([driver],home) as c:reject(c,"disk_detach",target="vdz")
    xml.write_text(original.replace(str(data),"/outside/other.qcow2"))
    with Client([driver],home) as c:reject(c,"disk_detach",target="vdb")
    xml.write_text(original)
    with Client([driver],home) as c:
        ok(c,"disk_create",name="extra",size_gib=1)
        for b in range(ord("d"),ord("z")+1):
            name=f"bus-{chr(b)}"
            p=home/"disks"/(name+".qcow2")
            run("qemu-img","create","-f","qcow2",p,"1M")
            assert ok(c,"disk_attach",name=name)["target"]=="vd"+chr(b)
        reject(c,"disk_attach",name="extra")
    print("off VM, bounded shutdown, capacity, protected disks and full bus OK")

async def main(tmp):
    remote=tmp/"guest";remote.mkdir()
    with tempfile.TemporaryDirectory() as path:
        home=Path(path)
        async with await asyncssh.listen("127.0.0.1",2222,server_factory=Lab,server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],process_factory=command,sftp_factory=lambda ch:asyncssh.SFTPServer(ch,chroot=str(remote))):
            await asyncio.to_thread(transfers,home,remote,sys.argv[1])
    edge_cases(tmp,sys.argv[1])

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:asyncio.run(main(Path(tmp)))
