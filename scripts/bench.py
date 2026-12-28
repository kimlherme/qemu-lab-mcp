"""Same client, transport and test driver for both executables."""
import asyncio,asyncssh,hashlib,math,statistics,os,sys,time,json,subprocess,tempfile
from pathlib import Path
from contract import Client,ok,reject
from time import perf_counter as clock

class Lab(asyncssh.SSHServer):
    auths=0
    def begin_auth(self,username): return True
    def public_key_auth_supported(self): return True
    def validate_public_key(self,username,key):
        return username=="lab" and key==self.authorized
    def auth_completed(self): Lab.auths+=1

async def command(p):
    if p.command=="slow":
        p.stdout.write("partial")
        await asyncio.sleep(2)
    elif p.command in ("exact","over"):
        p.stdout.write("x"*(2097152+(p.command=="over")))
        p.stderr.write("y"*(2097152+(p.command=="over")))
    else:
        p.stdout.write("ok")
        p.stderr.write("err")
    p.exit(7)

def rss(c,key):
    return int(next(line.split()[1] for line in Path(f"/proc/{c.proc.pid}/status").read_text().splitlines() if line.startswith(key+":")))

def summary(samples):
    return {"raw":samples,"p50":statistics.median(samples),"p95":sorted(samples)[math.ceil(.95*len(samples))-1]}

def digest(p):
    with p.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()

def measure(label,cmd,home,remote,quick):
    start=[];result={"failures":0}
    for _ in range(1 if quick else 30):
        t=clock()
        with Client(cmd,home) as c:
            start.append((clock()-t)*1000)
            assert len(c.tools)==18
    result["startup_ms"]=summary(start)
    (home/"ssh").mkdir(exist_ok=True)
    key=home/"ssh/id_ed25519"
    subprocess.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",str(key)],check=True)
    Lab.authorized=asyncssh.read_public_key(str(key)+".pub")
    with Client(cmd,home) as c:
        idle=[]
        for _ in range(1 if quick else 30):
            time.sleep(1)
            idle.append(rss(c,"VmRSS"))
        result["idle_kib"]=summary(idle)
        assert ok(c,"lab_status")["state"]=="running"
        auth=Lab.auths
        before=Path(os.environ["LAB_COUNTS"]).stat().st_size
        for name,kw in [("lab_status",{}),("guest_exec",{"command":"ok"})]:
            samples=[]
            for _ in range(3 if quick else 100):
                t=clock()
                v=ok(c,name,**kw)
                samples.append((clock()-t)*1000)
                if kw:assert (v["stdout"],v["stderr"],v["exit_code"])==("ok","err",7),v["exit_code"]
                else:assert v["state"]=="running"
            result[name+"_ms"]=summary(samples)
            if not kw:result["status_virsh"]=Path(os.environ["LAB_COUNTS"]).stat().st_size-before
        result["auth_count"]=Lab.auths-auth
        if label=="rust":
            assert result["auth_count"]==1 and result["status_virsh"]==0
            for cmdname in ("exact","over"):
                v=ok(c,"guest_exec",command=cmdname)
                for stream in ("stdout","stderr"):
                    assert len(v[stream])==2097152 and v[stream+"_truncated"]==(cmdname=="over")
            v=ok(c,"guest_exec",command="slow",timeout_seconds=1)
            assert v["timed_out"] and v["stdout"]=="partial" and v["exit_code"] is None
            v=ok(c,"guest_exec",command="ok",output_limit_bytes=1)
            assert v["stdout"]=="o" and v["stderr"]=="e" and v["stderr_truncated"]
            reject(c,"guest_download",source="/file",filename="../x")
            reject(c,"guest_upload",filename="../x",destination="/file")
        for mib in ([1] if quick else [64,1024]):
            path=home/"imports"/f"{mib}.bin"
            with path.open("wb") as f:
                for i in range(mib):f.write(bytes([i%251])*1048576)
            filename=path.name
            if label=="rust" and not quick and mib==1024:
                c.id+=1
                rid=c.id
                c.send(dict(method="tools/call",id=rid,params=dict(name="guest_upload",arguments=dict(filename=filename,destination="/cancel.bin"))))
                deadline=clock()+10
                while not any(remote.glob("*.part")) and clock()<deadline:time.sleep(.01)
                assert any(remote.glob("*.part"))
                t=clock()
                assert ok(c,"lab_status")["state"]=="running"
                result["status_during_upload_ms"]=(clock()-t)*1000
                c.send(dict(method="notifications/cancelled",params={"requestId":rid,"reason":"integration test"}))
                deadline=clock()+10
                while any(remote.glob("*.part")) and clock()<deadline:time.sleep(.05)
                assert not any(remote.glob("*.part")) and not (remote/"cancel.bin").exists()
            t=clock()
            assert ok(c,"guest_upload",filename=filename,destination="/"+filename)["bytes"]==path.stat().st_size
            up=clock()-t;t=clock()
            out=ok(c,"guest_download",filename=filename,source="/"+filename)
            down=clock()-t
            export=Path(out["path"])
            assert export.stat().st_mode&0o077==0
            checksum=digest(path)
            assert checksum==digest(remote/filename)==digest(export)
            result[f"sftp_{mib}MiB"]={"upload_s":up,"download_s":down,"sha256":checksum}
            (remote/filename).unlink()
        result["peak_kib"]=rss(c,"VmHWM")
    print(label,{k:v["p95"] if isinstance(v,dict) and "p95" in v else v for k,v in result.items()},flush=True)
    return result

async def main(root):
    remote=root/"guest";remote.mkdir()
    count=root/"count";count.touch();os.environ["LAB_COUNTS"]=str(count)
    import shutil
    wrapper=root/"virsh"
    wrapper.write_text('#!/bin/sh\nprintf x >> "$LAB_COUNTS"\nexec "'+shutil.which("virsh")+'" "$@"\n')
    wrapper.chmod(0o700)
    os.environ["PATH"]=str(root)+":"+os.environ["PATH"]
    py=[".venv/bin/python","-c","import server; server.LIBVIRT_URI='test:///default'; server.VM_NAME='test'; server.main()"]
    result={}
    async with await asyncssh.listen("127.0.0.1",2222,server_factory=Lab,server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],process_factory=command,sftp_factory=lambda ch:asyncssh.SFTPServer(ch,chroot=str(remote))):
        for name,cmd in [("rust",["target/driver"]),("python",py)]:
            home=root/name;home.mkdir()
            result[name]=await asyncio.to_thread(measure,name,cmd,home,remote,"--quick" in sys.argv)
            Path("reports/bench.json").write_text(json.dumps(result,indent=2))
if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:asyncio.run(main(Path(tmp)))
