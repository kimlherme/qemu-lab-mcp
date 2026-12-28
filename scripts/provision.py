"""Offline provisioning against two synthetic, verified qcow2 images."""
import os,tempfile,sys,json,subprocess
from pathlib import Path
from contract import Client,ok,reject
from disks import run,digest
def test(home,driver):
    env=os.environ
    env["LAB_TEST_DOMAIN"]=""
    a,b=home/"a",home/"b"
    for i,p in enumerate([a,b]):
        run("qemu-img","create","-f","qcow2",p,f"{8+i}M")
    env["LAB_TEST_IMAGE"]=str(a)
    env["LAB_FAIL_DEFINE"]="1"
    root=home/"vm/system.qcow2"
    meta=home/"lab.json"
    with Client([driver],home) as c:
        reject(c,"lab_provision")
        assert not any(p.exists() for p in (root,meta,home/"disks/lab-test.qcow2",home/"vm/cloud-init.iso"))
    del env["LAB_FAIL_DEFINE"]
    with Client([driver],home) as c:
        assert ok(c,"lab_provision")["status"]=="provisioned"
        v=ok(c,"lab_status")
        assert v["autostart"] is False and v["virtual_storage_bytes"]==32<<30
        assert ok(c,"lab_provision")["status"]=="already-provisioned"
        assert ok(c,"lab_provision",update_image=True)["status"]=="already-current"
        ok(c,"lab_start",wait_for_ssh=False)
        reject(c,"lab_provision")
        ok(c,"lab_force_stop")
        original=meta.read_bytes()
        meta.write_text("{}")
        reject(c,"lab_provision")
        meta.write_bytes(original)
    from xml.sax.saxutils import escape
    xml=home/"existing.xml"
    disks="".join(f'<disk type="file" device="disk"><driver name="qemu" type="qcow2"/><source file="{escape(str(p))}"/><target dev="{t}" bus="virtio"/></disk>' for t,p in [('vda',root),('vdb',home/"disks/lab-test.qcow2")])
    xml.write_text(f'<domain type="test"><name>test</name><memory unit="MiB">2560</memory><vcpu>2</vcpu><os><type>hvm</type></os><devices>{disks}</devices></domain>')
    env["LAB_TEST_DOMAIN"]=str(xml)
    env["LAB_TEST_IMAGE"]=str(b)
    initial=digest(root)
    env["LAB_CANCEL_AT"]="publish"
    with Client([driver],home) as c:
        reject(c,"lab_provision",update_image=True)
        assert original==meta.read_bytes() and initial==digest(root)
        saved=ok(c,"snapshot_list")["result"]
        assert len(saved)==1
        ok(c,"snapshot_delete",name=saved[0]["name"])
    del env["LAB_CANCEL_AT"]
    with Client([driver],home) as c:
        assert ok(c,"lab_provision",update_image=True)["status"]=="updated"
        assert json.loads(meta.read_text())["image_sha256"]==digest(b)
    print("provision, failed definition, incomplete state, interrupted update and successful update OK")
if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:test(Path(tmp),sys.argv[1])
