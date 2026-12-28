use crate::config::*;
use anyhow::{Result,ensure,Context};
use serde_json::Value;
use std::{collections::HashMap,path::{Path,PathBuf},process::{Command,Stdio},time::{Duration,Instant},io::Read};
use tokio_util::sync::CancellationToken;
pub struct Job{pub ct:CancellationToken,pub end:Instant}
impl Job{
 pub fn check(&self)->Result<()> {ensure!(!self.ct.is_cancelled()&&Instant::now()<self.end,"cancelled or timeout");Ok(())}
 pub fn run(&self,cmd:&mut Command,seconds:u64)->Result<Vec<u8>>{
 self.check()?;
 let end=self.end.min(Instant::now()+Duration::from_secs(seconds));
 let mut out=tempfile::tempfile()?;
 let mut child=cmd.stdin(Stdio::null()).stdout(out.try_clone()?).stderr(Stdio::null()).spawn()?;
 loop{
 if let Some(s)=child.try_wait()?{ensure!(s.success(),"command failed");break}
 if self.ct.is_cancelled()||Instant::now()>=end{let _=child.kill();let _=child.wait();anyhow::bail!("cancelled or timeout");}
 std::thread::sleep(Duration::from_millis(5));
 }
 use std::io::Seek;
 out.rewind()?;let mut bytes=vec![];out.take(1024*1024).read_to_end(&mut bytes)?;Ok(bytes)
 }
 pub fn info(&self,p:&Path)->Result<Value>{
 let v:Value=serde_json::from_slice(&self.run(Command::new("qemu-img").args(["info","--output=json"]).arg(p),30)?)?;
 ensure!(v["format"]=="qcow2" && v["virtual-size"].as_u64().is_some_and(|n|n>0),"invalid qcow2");Ok(v)
 }
 pub fn size(&self,p:&Path)->Result<u64>{self.info(p)?["virtual-size"].as_u64().context("size")}
 pub fn account(&self,cfg:&Config,sizes:&mut HashMap<PathBuf,u64>)->Result<u64>{
 let mut total=0u64;
 for dir in ["vm","disks","snapshots"]{
 for e in walkdir::WalkDir::new(cfg.path(dir)?){
 let e=e?;ensure!(!e.file_type().is_symlink());
 let p=e.path();
 if e.file_type().is_file()&&p.extension().and_then(|x|x.to_str()).is_some_and(|x|x.eq_ignore_ascii_case("img")||x.eq_ignore_ascii_case("qcow2")){
 let size=match sizes.get(p){Some(n)=>*n,None=>{let n=self.size(p)?;sizes.insert(p.into(),n);n}};
 total=total.checked_add(size).context("capacity overflow")?;
 }
 }
 }Ok(total)
 }
}
