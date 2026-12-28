from contract import Client,ok,reject
import os,tempfile,subprocess,json,hashlib,sys,fcntl
from pathlib import Path
from xml.sax.saxutils import escape

def run(*args):
    return subprocess.check_output([str(a) for a in args])

def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def fixture(home):
    for n in ("vm","images","disks","imports","exports"):
        (home/n).mkdir()
    base=home/"images/base.img"
    root=home/"vm/system.qcow2"
    data=home/"disks/lab-test.qcow2"
    run("qemu-img","create","-f","qcow2",base,"8M")
    run("qemu-img","create","-f","qcow2","-F","qcow2","-b",base,root)
    run("qemu-img","create","-f","qcow2",data,"8M")
    seed=home/"vm/cloud-init.iso"
    seed.touch()
    disks="".join(f'<disk type="file" device="disk"><driver name="qemu" type="{fmt}"/><source file="{escape(str(p))}"/><target dev="{t}" bus="virtio"/></disk>' for t,p,fmt in [('vda',root,'qcow2'),('vdb',data,'qcow2'),('vdc',seed,'raw')])
    xml=home/"test.xml"
    xml.write_text(f'<domain type="test"><name>test</name><memory unit="MiB">2560</memory><vcpu>2</vcpu><os><type>hvm</type></os><devices>{disks}</devices></domain>')
    os.environ["LAB_TEST_DOMAIN"]=str(xml)
    return root,data

def exercise(home,driver):
    root,data=fixture(home)
    with Client([driver],home) as c:
        status=ok(c,"lab_status")
        assert status["state"]=="shut off",status
        assert status["virtual_storage_bytes"]==16<<20
        (home/"disks/bad.qcow2").symlink_to(root)
        reject(c,"disk_create",name="bad",size_gib=1)
        (home/"disks/bad.qcow2").unlink()
        for n in ("lab-test","system","../escape",".","", "é","a"*65):
            reject(c,"disk_create",name=n,size_gib=1)
        for n in (0,-1,33):
            reject(c,"disk_create",name="invalid",size_gib=n)
        lock=(home/".writer.lock").open("a")
        fcntl.flock(lock,fcntl.LOCK_EX)
        reject(c,"disk_create",name="race",size_gib=1)
        lock.close()
        for expected in ("created","already-exists"):
            assert ok(c,"disk_create",name="extra",size_gib=1)["status"]==expected
        reject(c,"disk_create",name="extra",size_gib=2)
        assert ok(c,"disk_attach",name="extra")["target"]=="vdd"
        assert ok(c,"disk_attach",name="extra")["status"]=="already-attached"
        reject(c,"disk_delete",name="extra")
        for target in ("vda","vdc","sdz","vdA"):reject(c,"disk_detach",target=target)
        ok(c,"disk_detach",target="vdd")
        ok(c,"disk_delete",name="extra")
        (home/"imports/boot.iso").touch()
        (home/"imports/out.iso").symlink_to(root)
        for name in ("no.iso","../boot.iso","out.iso","file.txt"):reject(c,"iso_attach",filename=name)
        ok(c,"iso_attach",filename="boot.iso")
        assert ok(c,"iso_eject")["filename"]=="boot.iso"
        assert ok(c,"iso_eject")["status"]=="already-empty"
        ok(c,"lab_start",wait_for_ssh=False)
        assert ok(c,"lab_start",wait_for_ssh=False)["status"]=="already-running"
        reject(c,"snapshot_create",name="bad")
        ok(c,"lab_shutdown",timeout_seconds=1)
        if ok(c,"lab_status")["state"]!="shut off":ok(c,"lab_force_stop")
        assert ok(c,"lab_shutdown")["status"]=="already-off"
        ok(c,"lab_start",wait_for_ssh=False)
        assert ok(c,"lab_force_stop")["status"]=="stopped"
        assert ok(c,"lab_force_stop")["status"]=="already-off"
        snap=ok(c,"snapshot_create",name="keep",description="a"*600)
        assert len(snap["description"])==500 and len(snap["disks"])==2
        reject(c,"snapshot_create",name="keep")
        assert ok(c,"snapshot_list")["result"]==[snap]
        folder=home/"snapshots/keep"
        for t,p in zip(("vda","vdb"),(root,data)):
            copy=folder/(t+".qcow2")
            assert "backing-filename" not in json.loads(run("qemu-img","info","--output=json",copy))
            run("qemu-img","compare",copy,p)
        ok(c,"disk_detach",target="vdb")
        reject(c,"disk_delete",name="lab-test")
        reject(c,"snapshot_restore",name="keep")
        ok(c,"disk_attach",name="lab-test")
        path=folder/"snapshot.json"
        original=path.read_bytes()
        snap["disks"][0]["copy"]="../../disks/lab-test.qcow2"
        path.write_text(json.dumps(snap))
        reject(c,"snapshot_restore",name="keep")
        path.write_bytes(original)
        for p in (root,data):
            run("qemu-img","resize",p,"+1M")
        before=[digest(root),digest(data)]
    for phase in ["copy","validate","publish"]:
        os.environ["LAB_CANCEL_AT"]=phase
        with Client([driver],home) as c:
            reject(c,"snapshot_restore",name="keep")
            assert before==[digest(root),digest(data)] and not any((home/"tmp").iterdir())
        del os.environ["LAB_CANCEL_AT"]
    os.environ["LAB_CRASH_AFTER_FIRST"]="1"
    crashed=Client([driver],home)
    del os.environ["LAB_CRASH_AFTER_FIRST"]
    try:
        crashed.call("snapshot_restore",name="keep")
        raise AssertionError("expected interrupted restore")
    except RuntimeError:
        assert crashed.proc.wait(timeout=5)==86
    assert digest(root)!=before[0] and digest(data)==before[1]
    with Client([driver],home) as c:
        assert (home/"transaction.json").is_file()
        ok(c,"lab_start",wait_for_ssh=False)
        assert before==[digest(root),digest(data)] and not (home/"transaction.json").exists()
        ok(c,"lab_force_stop")
        ok(c,"snapshot_restore",name="keep")
        for target,p in zip(("vda","vdb"),(root,data)):run("qemu-img","compare",p,folder/(target+".qcow2"))
        for expected in ("deleted","not-found"):
            assert ok(c,"snapshot_delete",name="keep")["status"]==expected
    print("lifecycle, disks, ISO, independent snapshots, process crash, rollback and restore OK")

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp),sys.argv[1])
