#![forbid(unsafe_code)]

mod files;
mod hub;
mod push;
mod server;
mod wire;

use rmcp::{ServiceExt, service::ServerInitializeError};
use std::{error::Error, process::ExitCode, time::Duration};
use tokio::signal::unix::{SignalKind, signal};

use hub::{Config, Push, SHUTDOWN};
use server::Shim;
use wire::Stdio;

async fn run(config: Config) -> Result<(), Box<dyn Error>> {
    let shim = Shim::new(config)?;
    let wire = Stdio::open(shim.acks.clone(), shim.config.push == Push::Claude)?;
    let mut terminate = signal(SignalKind::terminate())?;
    let mut interrupt = signal(SignalKind::interrupt())?;
    let mut hangup = signal(SignalKind::hangup())?;
    let serve = async {
        let _ = shim.caps().await;
        match server::BusServer(shim.clone()).serve(wire).await {
            Ok(running) => {
                running.waiting().await?;
            }
            Err(ServerInitializeError::ConnectionClosed(_)) => {}
            Err(e) => return Err(Box::new(e) as Box<dyn Error>),
        }
        Ok::<_, Box<dyn Error>>(())
    };
    let result = tokio::select! {
        result = serve => result,
        _ = terminate.recv() => Ok(()),
        _ = interrupt.recv() => Ok(()),
        _ = hangup.recv() => Ok(()),
    };
    let _ = tokio::time::timeout(SHUTDOWN, shim.shutdown()).await;
    result
}

fn main() -> ExitCode {
    let config = match Config::load() {
        Ok(config) => config,
        Err(error) => {
            eprintln!("bus-shim: {error}");
            return ExitCode::from(2);
        }
    };
    let result = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build();
    let runtime = match result {
        Ok(runtime) => runtime,
        Err(_) => return ExitCode::FAILURE,
    };
    let result = runtime.block_on(run(config));
    // A client can signal while keeping stdin open. Don't wait for that blocking read.
    runtime.shutdown_timeout(Duration::from_millis(10));
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => {
            eprintln!("bus-shim: MCP connection ended before initialization or transport failed");
            ExitCode::FAILURE
        }
    }
}
