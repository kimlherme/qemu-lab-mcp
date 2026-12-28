use crate::{config::*,job::Job};
use anyhow::{Result,ensure,Context,bail};
use russh::{client,keys::{self,ssh_key,PrivateKeyWithHashAlg},ChannelMsg};
use russh_sftp::{client::SftpSession,protocol::OpenFlags};
use serde_json::{json,Value};
use std::{sync::Arc,fs,os::unix::fs::OpenOptionsExt,path::Path,time::Duration};
use tokio::{sync::Mutex,io::{AsyncRead,AsyncReadExt,AsyncWrite,AsyncWriteExt},time::{timeout,sleep}};
const HOST:&str="127.0.0.1";
const LIMIT:usize=2<<20;
struct Host(Config);
impl client::Handler for Host{
 type Error=anyhow::Error;
 async fn check_server_key(&mut self,key:&ssh_key::PublicKey)->Result<bool>{
 let _lock=self.0.lock(".pin.lock")?;
 let path=self.0.path("ssh/known_hosts")?;
 if path.try_exists()?{return Ok(keys::check_known_hosts_path(HOST,PORT,key,path)?)}
 keys::known_hosts::learn_known_hosts_path(HOST,PORT,key,path)?;Ok(true)
 }
}
type Session=Arc<client::Handle<Host>>;
#[derive(Default)]
pub struct Guest(Mutex<Option<(u32,Session)>>);
impl Guest{
 pub async fn reset(&self){self.0.lock().await.take();}
 async fn session(&self,c:&Config,id:u32)->Result<Session>{
 let mut slot=self.0.lock().await;
 if let Some((last,h))=slot.as_ref()&&*last==id&&!h.is_closed(){return Ok(h.clone())}
 slot.take();
 let key=keys::load_secret_key(c.path("ssh/id_ed25519")?,None)?;
 let mut h=client::connect(Arc::new(client::Config::default()),(HOST,PORT),Host(c.clone())).await?;
 let auth=h.authenticate_publickey("lab",PrivateKeyWithHashAlg::new(Arc::new(key),None)).await?;
 ensure!(auth.success(),"SSH authentication");
 let session=Arc::new(h);*slot=Some((id,session.clone()));Ok(session)
 }
 pub async fn ready(&self,c:&Config,id:u32,job:&Job)->Result<()>{
 timeout(Duration::from_secs(180),async{
 loop{job.check()?;if let Ok(Ok(_))=timeout(Duration::from_secs(6),self.session(c,id)).await{return Ok(())}
 sleep(Duration::from_secs(2)).await;}
 }).await?
 }
 pub async fn call(&self,c:&Config,id:u32,job:&Job,op:&str,a:&Value)->Result<Value>{
 if op=="guest_exec"{
 let command=a["command"].as_str().context("command")?;
 ensure!(!command.trim().is_empty()&&command.chars().count()<=100000&&!command.contains('\0'));
 let limit=a["output_limit_bytes"].as_u64().context("limit")? as usize;
 ensure!((1..=LIMIT).contains(&limit));
 let h=timeout(Duration::from_secs(10),self.session(c,id)).await??;
 return execute(&h,job,command,a["timeout_seconds"].as_i64().unwrap_or(120).clamp(1,900) as u64,limit).await
 }
 let filename=a["filename"].as_str().context("filename")?;valid(filename,128)?;
 let upload=op=="guest_upload";
 let guest=a[if upload{"destination"}else{"source"}].as_str().context("guest path")?;
 ensure!(guest.starts_with('/')&&!guest.chars().any(char::is_control)&&guest.chars().count()<=2048);
 // Serialize reservations across processes, independently of the VM writer lock.
 let _reserved=c.lock(".transfers.lock")?;
 let used=usage(c)?;ensure!(used<=16*GIB);
 let path=c.path(format!("{}/{filename}",if upload{"imports"}else{"exports"}))?;
 let local=if upload{
 ensure!(path.is_file());
 let f=fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW).open(&path)?;
 ensure!(f.metadata()?.len()<=8*GIB);Some(tokio::fs::File::from_std(f))
 }else{None};
 let h=timeout(Duration::from_secs(10),self.session(c,id)).await??;
 let ch=h.channel_open_session().await?;ch.request_subsystem(true,"sftp").await?;
 let sftp=Arc::new(SftpSession::new(ch.into_stream()).await?);
 sftp.set_timeout(30);
 if let Some(mut source)=local{
 let n=source.metadata().await?.len();
 let parent=Path::new(guest).parent().context("guest directory")?.to_str().context("path")?;
 ensure!(sftp.canonicalize(parent).await?==parent);
 let temp=format!("{}/.lab-{}-{}.part",parent.trim_end_matches('/'),std::process::id(),chrono::Utc::now().timestamp_nanos_opt().context("time")?);
 let mut out=sftp.open_with_flags(&temp,OpenFlags::WRITE|OpenFlags::CREATE|OpenFlags::EXCLUDE).await?;
 let mut guard=RemoteTemp(Some((sftp.clone(),temp.clone())));
 let result=async{
 copy(job,&mut source,&mut out,n).await?;out.shutdown().await?;
 ensure!(sftp.metadata(&temp).await?.size==Some(n));job.check()?;
 if sftp.try_exists(guest).await?{
 // OpenSSH SFTP v3 rename refuses an existing target. mv -T uses
 // rename within this guest directory without following a target symlink.
 let quote=|p:&str|format!("'{}'",p.replace('\'',"'\"'\"'"));
 let cmd=format!("mv -fT -- {} {}",quote(&temp),quote(guest));
 ensure!(execute(&h,job,&cmd,30,1024).await?["exit_code"]==0);
 }else{sftp.rename(&temp,guest).await?;}
 Ok(json!({"status":"uploaded","filename":filename,"destination":guest,"bytes":n}))
 }.await;
 if result.is_err(){let _=sftp.remove_file(&temp).await;}
 guard.0=None;result
 }else{
 ensure!(sftp.canonicalize(guest).await?==guest);
 let mut source=sftp.open(guest).await?;
 let meta=source.metadata().await?;let n=meta.size.context("unknown size")?;
 ensure!(meta.is_regular()&&n<=8*GIB&&used+n<=16*GIB);
 let tmp=tempfile::NamedTempFile::new_in(c.path("tmp")?)?;
 let mut to=tokio::fs::File::from_std(tmp.reopen()?);
 copy(job,&mut source,&mut to,n).await?;to.sync_all().await?;job.check()?;
 ensure!(usage(c)?+n<=16*GIB&&path==c.path(format!("exports/{filename}"))?);
 tmp.persist(&path)?;
 Ok(json!({"status":"downloaded","filename":filename,"source":guest,"bytes":n,"path":path}))
 }
 }
}
struct RemoteTemp(Option<(Arc<SftpSession>,String)>);
impl Drop for RemoteTemp{
 fn drop(&mut self){if let Some((sftp,path))=self.0.take(){tokio::spawn(async move{let _=sftp.remove_file(path).await;});}}
}
fn usage(c:&Config)->Result<u64>{
 let mut total=0u64;
 for dir in ["imports","exports"]{for e in fs::read_dir(c.path(dir)?)?{
 let e=e?;let kind=e.file_type()?;ensure!(!kind.is_symlink());
 if kind.is_file(){total=total.checked_add(e.metadata()?.len()).context("size overflow")?;}
 }}Ok(total)
}
async fn copy(job:&Job,r:&mut (impl AsyncRead+Unpin),w:&mut (impl AsyncWrite+Unpin),size:u64)->Result<()>{
 ensure!(size<=8*GIB);let mut bytes=0;let mut buf=vec![0;65536];
 loop{
 job.check()?;
 let n=tokio::select!{v=r.read(&mut buf)=>v?,_=job.ct.cancelled()=>bail!("cancelled")};
 if n==0{break}
 bytes+=n as u64;ensure!(bytes<=size);
 w.write_all(&buf[..n]).await?;
 }
 ensure!(bytes==size);w.flush().await?;job.check()
}
fn append(buf:&mut Vec<u8>,truncated:&mut bool,part:&[u8],limit:usize){
 let n=part.len().min(limit-buf.len());buf.extend_from_slice(&part[..n]);*truncated|=n<part.len();
}
async fn execute(h:&Session,job:&Job,command:&str,seconds:u64,limit:usize)->Result<Value>{
 let mut ch=timeout(Duration::from_secs(10),h.channel_open_session()).await??;
 ch.exec(true,command.as_bytes()).await?;ch.eof().await?;
 let (mut out,mut err,mut ot,mut et,mut code)=(vec![],vec![],false,false,None);
 let timer=sleep(Duration::from_secs(seconds));tokio::pin!(timer);
 let timed_out=loop{
 tokio::select!{
 biased;
 _=job.ct.cancelled()=>{let _=ch.close().await;bail!("cancelled")},
 _=&mut timer=>{let _=ch.close().await;code=None;break true},
 msg=ch.wait()=>match msg{
 Some(ChannelMsg::Data{data})=>append(&mut out,&mut ot,&data,limit),
 Some(ChannelMsg::ExtendedData{data,..})=>append(&mut err,&mut et,&data,limit),
 Some(ChannelMsg::ExitStatus{exit_status})=>code=Some(exit_status),
 Some(ChannelMsg::ExitSignal{..})=>code=Some(u32::MAX),
 Some(ChannelMsg::Failure)=>bail!("SSH request failed"),
 None|Some(ChannelMsg::Close)=>{ensure!(code.is_some(),"transport lost");break false}
 _=>()
 }
 }
 };
 Ok(json!({"exit_code":code.map(|n|n as i32),"stdout":String::from_utf8_lossy(&out),"stderr":String::from_utf8_lossy(&err),"timed_out":timed_out,"stdout_truncated":ot,"stderr_truncated":et}))
}
