"""Use only the separately compiled kvm-smoke binary with a private libvirt session."""
import os,subprocess,tempfile,socket,sys,shutil
from pathlib import Path
from contract import Client,ok
VM="ubuntu-lab-rc-smoke"

def virsh(*args):
    return subprocess.check_output(["virsh","-c","qemu:///session",*args],text=True,timeout=20)

def smoke(tmp,binary):
    home=tmp/"lab"
    for p in (home/"runtime",tmp/"config",tmp/"cache",tmp/"data"):
        p.mkdir(mode=0o700,parents=True)
    os.environ.update(HOME=str(tmp),XDG_CONFIG_HOME=str(tmp/"config"),XDG_CACHE_HOME=str(tmp/"cache"),
        XDG_DATA_HOME=str(tmp/"data"),XDG_RUNTIME_DIR=str(home/"runtime"),QEMU_LAB_HOME=str(home))
    with socket.socket() as probe:probe.bind(("127.0.0.1",32222))
    assert not virsh("list","--all","--name").strip(),"session not isolated"
    assert os.access("/dev/kvm",os.R_OK|os.W_OK)
    assert any(p.is_socket() for p in (home/"runtime/libvirt").glob("*sock")),"missing private socket"
    with Client([binary],home) as c:
        v=ok(c,"lab_status")
        assert v["vm"]==VM and v["state"]=="not-provisioned" and not v["blockers"],v
        print("isolated session ready",flush=True)
        try:
            assert ok(c,"lab_provision")["status"]=="provisioned"
            assert ok(c,"lab_provision")["status"]=="already-provisioned"
            print("provisioned",flush=True)
            assert ok(c,"lab_start")["ssh_ready"]
            assert ok(c,"guest_exec",command="printf kvm-smoke")["stdout"]=="kvm-smoke"
            print("KVM boot and SSH OK",flush=True)
            (home/"imports/probe.txt").write_bytes(b"qemu-lab-smoke\n")
            ok(c,"guest_upload",filename="probe.txt",destination="/tmp/probe.txt")
            ok(c,"guest_download",filename="probe.txt",source="/tmp/probe.txt")
            assert (home/"exports/probe.txt").read_bytes()==(home/"imports/probe.txt").read_bytes()
            assert ok(c,"lab_shutdown")["status"]=="shutoff"
            ok(c,"snapshot_create",name="booted")
            ok(c,"snapshot_restore",name="booted")
            assert ok(c,"lab_status")["state"]=="shut off"
            print("round trip, ACPI, snapshot and restore OK",flush=True)
        finally:
            if VM in virsh("list","--all","--name").split():
                if VM in virsh("list","--name").split():virsh("destroy",VM)
                virsh("undefine",VM,"--nvram")
    assert not virsh("list","--all","--name").strip()

if __name__=="__main__":
    root=Path(tempfile.mkdtemp(prefix="ql-",dir=Path.home()/"Work"))
    try:
        smoke(root,str(Path(sys.argv[1]).resolve()))
    finally:
        if os.environ.get("HOME")==str(root) and not virsh("list","--all","--name").strip():
            shutil.rmtree(root)
        else:print("preserved isolated directory",root)
