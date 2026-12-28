use crate::{
    config::Config,
    error::failure,
    hypervisor::{self, Hypervisor},
    job::Job,
};
use anyhow::{Result, ensure};
use rmcp::{ErrorData, RoleServer, ServerHandler, model::*, service::RequestContext};
use serde_json::{Value, json};
use std::{
    sync::Arc,
    time::{Duration, Instant},
};

pub struct Server {
    guest: crate::guest::Guest,
    cfg: Config,
    hv: Arc<Hypervisor>,
    tools: Vec<Tool>,
}
impl Server {
    pub fn new(cfg: Config) -> Result<Self> {
        let mut tools: Vec<Value> = serde_json::from_str(include_str!("tools.json"))?;
        for t in &mut tools {
            if t["name"] == "guest_exec" {
                t["inputSchema"]["properties"]["output_limit_bytes"] =
                    json!({"type":"integer","minimum":1,"maximum":2097152,"default":2097152});
            }
        }
        Ok(Self {
            guest: Default::default(),
            cfg,
            hv: Arc::default(),
            tools: serde_json::from_value(Value::Array(tools))?,
        })
    }
    async fn dispatch(&self, name: String, args: Value, job: Job) -> Result<Value> {
        let cfg = self.cfg.clone();
        let hv = self.hv.clone();
        let domain_id = || {
            let hv = self.hv.clone();
            tokio::task::spawn_blocking(move || -> Result<u32> {
                let domain = hv.connect()?.domain()?;
                ensure!(domain.is_active()?);
                domain
                    .get_id()
                    .ok_or_else(|| anyhow::anyhow!("no active domain"))
            })
        };
        if name.starts_with("guest_") {
            if name == "guest_exec" {
                crate::guest::command_text(&args)?;
            }
            let id = domain_id().await??;
            return tokio::time::timeout_at(
                job.end.into(),
                self.guest.call(&cfg, id, &job, &name, &args),
            )
            .await?;
        }
        let wait = name == "lab_start" && args["wait_for_ssh"] == true;
        if matches!(
            name.as_str(),
            "lab_shutdown" | "lab_force_stop" | "snapshot_restore" | "lab_provision"
        ) {
            self.guest.reset().await;
        }
        let token = job.ct.clone();
        let end = job.end;
        let result = tokio::task::spawn_blocking(move || match name.as_str() {
            "lab_status" => hypervisor::status(&cfg, &hv, &job),
            "snapshot_list" => Ok(json!({"result":cfg.snapshots()?})),
            _ => crate::lifecycle::mutate(&cfg, &hv, &job, &name, &args),
        })
        .await??;
        if result["status"] == "started" {
            self.guest.reset().await;
        }
        if wait {
            let id = domain_id().await??;
            self.guest
                .ready(&self.cfg, id, &Job { ct: token, end })
                .await?;
        }
        Ok(result)
    }
}
impl ServerHandler for Server {
    fn get_info(&self) -> ServerInfo {
        let mut info = ServerInfo::default();
        info.capabilities = ServerCapabilities::builder().enable_tools().build();
        info.server_info.name = "qemu-lab".into();
        info.server_info.version = env!("CARGO_PKG_VERSION").into();
        info
    }
    async fn list_tools(
        &self,
        _: Option<PaginatedRequestParams>,
        _: RequestContext<RoleServer>,
    ) -> Result<ListToolsResult, ErrorData> {
        Ok(ListToolsResult::with_all_items(self.tools.clone()))
    }
    fn get_tool(&self, name: &str) -> Option<Tool> {
        self.tools.iter().find(|t| t.name == name).cloned()
    }
    async fn call_tool(
        &self,
        r: CallToolRequestParams,
        ctx: RequestContext<RoleServer>,
    ) -> Result<CallToolResult, ErrorData> {
        let name = r.name.to_string();
        let Some(tool) = self.get_tool(&name) else {
            return Err(ErrorData::invalid_params("unknown tool", None));
        };
        let mut args = Value::Object(r.arguments.unwrap_or_default());
        if validate(&mut args, &tool.input_schema).is_err() {
            return Ok(failure(&name));
        }
        let ct = ctx.ct.child_token();
        let _cancel = ct.clone().drop_guard();
        let job = Job {
            ct: ct.clone(),
            end: Instant::now() + Duration::from_secs(3500),
        };
        let call = self.dispatch(name.clone(), args, job);
        tokio::pin!(call);
        let mut tick = tokio::time::interval(Duration::from_secs(5));
        tick.tick().await;
        let start = Instant::now();
        loop {
            tokio::select! {
            result=&mut call=>return Ok(match result{Ok(v)=>CallToolResult::structured(v),Err(e)=>{if cfg!(feature="test-driver")&&!name.starts_with("guest_"){eprintln!("{name}: {e:#}");}failure(&name)}}),
            _=tick.tick()=>{if let Some(token)=ctx.meta.get_progress_token(){
            let _=ctx.peer.notify_progress(ProgressNotificationParam::new(token,start.elapsed().as_secs_f64())).await;
            }}
            }
        }
    }
}
fn validate(args: &mut Value, schema: &serde_json::Map<String, Value>) -> Result<()> {
    for key in schema
        .get("required")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        ensure!(args.get(key.as_str().unwrap_or_default()).is_some());
    }
    for (k, spec) in schema["properties"].as_object().unwrap() {
        if args.get(k).is_none()
            && let Some(v) = spec.get("default")
        {
            args[k] = v.clone();
        }
        let v = &args[k];
        ensure!(match spec["type"].as_str() {
            Some("integer") => v.is_i64(),
            Some("string") => v.is_string(),
            Some("boolean") => v.is_boolean(),
            _ => false,
        });
    }
    Ok(())
}
