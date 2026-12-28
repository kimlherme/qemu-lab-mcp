use crate::{config::*, hypervisor::*, job::Job, storage::attached, transaction};
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use xmltree::Element;

pub fn mutate(cfg: &Config, hv: &Hypervisor, job: &Job, name: &str, args: &Value) -> Result<Value> {
    let _lock = cfg.lock(".writer.lock")?;
    let conn = hv.connect()?;
    if cfg.path("transaction.json")?.try_exists()? {
        ensure!(state(&conn.domain()?)? == "shut off");
        transaction::recover(cfg)?;
    }
    job.check()?;
    if name == "lab_provision" {
        return job.provision(cfg, &conn, args["update_image"] == true);
    }
    if !name.starts_with("lab_") {
        return job.storage(cfg, &conn, name, args);
    }
    let d = conn.domain()?;
    let s = state(&d)?;
    match name {
        "lab_start" => {
            let wait = args["wait_for_ssh"] == true;
            if matches!(s, "running" | "blocked" | "paused") {
                return Ok(json!({"status":"already-running","state":s,"ssh_ready":wait}));
            }
            ensure!(s == "shut off");
            if !cfg!(feature = "test-driver") {
                let disks = attached(cfg, &Element::parse(d.get_xml_desc(2)?.as_bytes())?)?;
                ensure!(disks.get("vda") == Some(&cfg.path(ROOT)?));
            }
            d.create()?;
            Ok(json!({"status":"started","ssh":format!("127.0.0.1:{PORT}"),"ssh_ready":wait}))
        }
        "lab_shutdown" => {
            if s == "shut off" {
                return Ok(json!({"status":"already-off"}));
            }
            #[cfg(feature = "test-driver")]
            let stuck = std::env::var_os("LAB_SIMULATE_STUCK").is_some();
            #[cfg(not(feature = "test-driver"))]
            let stuck = false;
            if !stuck {
                d.shutdown()?;
            }
            let end = Instant::now()
                + Duration::from_secs(
                    args["timeout_seconds"]
                        .as_i64()
                        .unwrap_or(120)
                        .clamp(1, 600) as u64,
                );
            loop {
                job.check()?;
                let s = state(&d)?;
                if s == "shut off" {
                    return Ok(json!({"status":"shutoff","method":"acpi"}));
                }
                if Instant::now() >= end {
                    return Ok(
                        json!({"status":"timeout","state":s,"message":"A VM continua ligada; use lab_force_stop se necessário."}),
                    );
                }
                std::thread::sleep(Duration::from_millis(200));
            }
        }
        "lab_force_stop" => {
            if !d.is_active()? {
                return Ok(json!({"status":"already-off"}));
            }
            d.destroy()?;
            Ok(
                json!({"status":"stopped","method":"power-cut","warning":"Dados não sincronizados no guest podem se perder."}),
            )
        }
        _ => anyhow::bail!("unknown operation"),
    }
}
