mod lifecycle;
mod provision;
mod guest;
mod storage;
mod transaction;
mod job;
mod config;
mod error;
mod hypervisor;
mod mcp;

use anyhow::Result;
use rmcp::ServiceExt;

fn main() -> Result<()> {
    let config = config::Config::init()?;
    tracing_subscriber::fmt().with_writer(std::io::stderr).with_max_level(tracing::Level::WARN).init();
    tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build()?.block_on(async {
        let service = mcp::Server::new(config)?.serve(rmcp::transport::stdio()).await?;
        service.waiting().await?;
        Ok(())
    })
}
