use std::{
    future::pending,
    process::Stdio,
    sync::{Arc, atomic::Ordering},
    time::Duration,
};

use reqwest::{Method, StatusCode};
use rmcp::{
    model::{CustomNotification, ServerNotification},
    service::{Peer, RoleServer},
};
use serde_json::{Value, json};
use tokio::{
    process::Command,
    time::{Instant, sleep_until},
};

use crate::{
    hub::{Hub, Push},
    server::{Session, Shim},
};

const DEBOUNCE: Duration = Duration::from_secs(3);
const BUSY_RETRY: Duration = Duration::from_secs(1);

fn last_activity(shim: &Shim) -> Instant {
    shim.last_activity
        .lock()
        .map(|last| *last)
        .unwrap_or_else(|_| Instant::now())
}

async fn deliver(
    shim: &Shim,
    peer: &Peer<RoleServer>,
    thread_id: Option<&str>,
    text: String,
    unread: u64,
) -> bool {
    match shim.config.push {
        Push::Claude => peer
            .send_notification(ServerNotification::CustomNotification(
                CustomNotification::new(
                    "notifications/claude/channel",
                    Some(json!({
                        "content": text, "meta": {"unread": unread.to_string()},
                    })),
                ),
            ))
            .await
            .is_ok(),
        Push::Codex => {
            let Some(id) = thread_id else {
                return false;
            };
            let status = Command::new(&shim.config.codex_bin)
                .args(["queue", "--thread", id, "--message", &text])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .kill_on_drop(true)
                .status();
            tokio::time::timeout(Duration::from_secs(30), status)
                .await
                .is_ok_and(|result| result.is_ok_and(|status| status.success()))
        }
        Push::Off => false,
    }
}

pub async fn listen(
    shim: Arc<Shim>,
    session: Session,
    peer: Peer<RoleServer>,
    thread_id: Option<String>,
) {
    let mut attempt: usize = 0;
    let mut last_sent: Option<Instant> = None;
    let mut notified = false;
    let mut deadline = None;
    let mut senders = Vec::<String>::new();
    loop {
        let stream = shim
            .hub
            .request(Method::GET, &["v1", "stream"], Some(&session.token))
            .header("Accept", "text/event-stream")
            .timeout(Duration::from_secs(3600));
        if let Ok(mut response) = stream.send().await {
            if response.status() == StatusCode::UNAUTHORIZED {
                return;
            }
            if response.status().is_success() {
                let mut buffer = Vec::new();
                let mut event = String::new();
                let mut data = String::new();
                let mut unread_check = None;
                loop {
                    tokio::select! {
                        biased;
                        chunk = tokio::time::timeout(Duration::from_secs(60), response.chunk()) => {
                            let Ok(Ok(Some(chunk))) = chunk else { break; };
                            buffer.extend_from_slice(&chunk);
                            if buffer.len() > 1024 * 1024 { break; }
                            let mut cursor = 0;
                            while let Some(width) = buffer[cursor..].iter().position(|&c| c == b'\n') {
                                let line = String::from_utf8_lossy(&buffer[cursor..cursor + width]);
                                cursor += width + 1;
                                let line = line.trim_end_matches('\r');
                                if let Some(value) = line.strip_prefix("event:") {
                                    event = value.trim().to_owned();
                                } else if let Some(value) = line.strip_prefix("data:") {
                                    if !data.is_empty() { data.push('\n'); }
                                    data.push_str(value.trim_start());
                                } else if line.is_empty() {
                                    let should_check = match event.as_str() {
                                        "error" => return,
                                        "hello" => {
                                            attempt = 0;
                                            // The disconnected stream may have missed an inbox drain.
                                            notified = false;
                                            deadline = None;
                                            unread_check = None;
                                            senders.clear();
                                            true
                                        }
                                        "inbox" if !notified => {
                                            if let Ok(value) = serde_json::from_str::<Value>(&data)
                                                && let Some(sender) = value["from"].as_str()
                                                && !senders.iter().any(|name| name == sender)
                                            {
                                                senders.push(sender.to_owned());
                                            }
                                            true
                                        }
                                        "delivery" => {
                                            if let Ok(value) = serde_json::from_str::<Value>(&data)
                                                && value["identity"].as_str() == Some(session.name.as_str())
                                            {
                                                match value["unread"].as_u64() {
                                                    Some(0) => {
                                                        notified = false;
                                                        deadline = None;
                                                        unread_check = None;
                                                        senders.clear();
                                                        false
                                                    }
                                                    // Leased messages are still included in this stream count.
                                                    Some(unread) => !notified && unread > value["leased"].as_u64().unwrap_or_default(),
                                                    None => false,
                                                }
                                            } else {
                                                false
                                            }
                                        }
                                        _ => false,
                                    };
                                    if should_check {
                                        deadline.get_or_insert_with(|| {
                                            let debounce = Instant::now() + DEBOUNCE;
                                            last_sent.map_or(debounce, |last| debounce.max(last + shim.config.push_interval))
                                        });
                                    }
                                    event.clear();
                                    data.clear();
                                }
                            }
                            buffer.drain(..cursor);
                        }
                        _ = sleep_until(deadline.unwrap_or_else(Instant::now)), if deadline.is_some() && unread_check.is_none() => {
                            let seen = last_activity(&shim);
                            if shim.whole_reads.load(Ordering::Relaxed) > 0 {
                                deadline = Some(Instant::now() + BUSY_RETRY);
                                continue;
                            }
                            let quiet_at = seen + shim.config.push_quiet;
                            if Instant::now() < quiet_at {
                                deadline = Some(quiet_at);
                                continue;
                            }
                            let req = shim.hub.request(Method::GET, &["v1", "threads"], Some(&session.token)).query(&[("mine", "true")]);
                            deadline = None;
                            unread_check = Some((seen, Box::pin(Hub::json(req, false))));
                        }
                        result = async {
                            match unread_check.as_mut() {
                                Some((_, query)) => query.await,
                                None => pending().await,
                            }
                        } => {
                            let Some((seen, _)) = unread_check.take() else { continue; };
                            let threads = match result {
                                Ok(value) => value,
                                Err(e) if e.status == Some(StatusCode::UNAUTHORIZED) => return,
                                Err(_) => {
                                    deadline = Some(Instant::now() + shim.config.push_interval);
                                    continue;
                                }
                            };
                            let reading = shim.whole_reads.load(Ordering::Relaxed) > 0;
                            if seen != last_activity(&shim) || reading {
                                deadline = Some(Instant::now() + if reading { BUSY_RETRY } else { DEBOUNCE });
                                continue;
                            }
                            let counts = threads.as_array().into_iter().flatten().filter_map(|t| t["unread_count"].as_u64().filter(|&n| n > 0));
                            let unread = counts.clone().sum::<u64>();
                            if unread > 0 {
                                let nthreads = counts.count();
                                let plural = if unread == 1 { "" } else { "s" };
                                let where_ = if nthreads > 1 { format!(" in {nthreads} threads") } else { String::new() };
                                let latest = if senders.is_empty() { String::new() } else { format!(", latest from {}", senders.join(", ")) };
                                let text = format!("agentbus: {unread} unread message{plural}{where_}{latest}");
                                if deliver(&shim, &peer, thread_id.as_deref(), text, unread).await {
                                    last_sent = Some(Instant::now());
                                    notified = true;
                                    deadline = None;
                                }
                            }
                            if deadline.is_none() {
                                senders.clear();
                            }
                        }
                    }
                }
            }
        }
        let delays = [1, 2, 5, 10, 30];
        let delay = delays[attempt.min(delays.len() - 1)];
        attempt = attempt.saturating_add(1);
        tokio::time::sleep(Duration::from_secs(delay)).await;
    }
}
