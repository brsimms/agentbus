use std::{
    collections::BTreeSet,
    path::Path,
    sync::{
        Arc, Mutex as SyncMutex,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use hmac::{Hmac, Mac};
use reqwest::{Method, StatusCode};
use rmcp::{
    ServerHandler,
    model::*,
    service::{RequestContext, RoleServer},
};
use serde_json::{Value, json};
use sha2::Sha256;
use tokio::{
    sync::{Mutex, OnceCell, RwLock},
    task::JoinHandle,
    time::Instant,
};
use ulid::Ulid;

use crate::{
    files,
    hub::{Config, Hub, Push, SHUTDOWN},
    wire::{Acks, Delivery},
};

type Context = RequestContext<RoleServer>;
type Answer = Result<(String, Value), String>;

#[derive(Clone)]
pub struct Session {
    pub token: String,
    pub(crate) name: String,
    group: String,
    read_only: bool,
}

pub struct Shim {
    pub hub: Hub,
    pub config: Config,
    pub acks: Arc<Acks>,
    info: ServerConfig,
    tools: Vec<Tool>,
    cap: OnceCell<f64>,
    session: RwLock<Option<Session>>,
    join_lock: Mutex<()>,
    tasks: Mutex<Vec<JoinHandle<()>>>,
    codex_thread: Mutex<Option<String>>,
    pub last_activity: SyncMutex<Instant>,
    pub whole_reads: AtomicUsize,
}

struct WholeRead<'a>(&'a AtomicUsize);

impl Drop for WholeRead<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::Relaxed);
    }
}

fn array(value: &Value) -> &[Value] {
    value.as_array().map(Vec::as_slice).unwrap_or_default()
}

fn s(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

fn b(value: &Value) -> bool {
    value.as_bool().unwrap_or_default()
}

fn n(value: &Value) -> u64 {
    value.as_u64().unwrap_or_default()
}

fn omit(value: &mut Value, key: &str) {
    if let Some(map) = value.as_object_mut() {
        map.shift_remove(key);
    }
}

fn fields(value: &Value, keys: &[&str]) -> Value {
    Value::Object(
        keys.iter()
            .map(|&key| (key.to_owned(), value[key].clone()))
            .collect(),
    )
}

fn peers(value: &Value) -> String {
    let names = array(value).iter().map(s).collect::<Vec<_>>();
    if names.is_empty() {
        "none".into()
    } else {
        names.join(", ")
    }
}

fn query(args: &Value, keys: &[&str]) -> Vec<(String, String)> {
    keys.iter()
        .filter_map(|&key| {
            let value = &args[key];
            (!value.is_null()).then(|| {
                (
                    key.to_owned(),
                    value
                        .as_str()
                        .map(str::to_owned)
                        .unwrap_or_else(|| value.to_string()),
                )
            })
        })
        .collect()
}

fn messages(res: &Value) -> Vec<Value> {
    array(&res["messages"])
        .iter()
        .cloned()
        .map(|mut m| {
            omit(&mut m, "seq");
            m
        })
        .collect()
}

fn compact_messages(rows: &[Value]) -> (Vec<Value>, Option<&str>) {
    let batch_thread = rows
        .first()
        .and_then(|m| m["thread"].as_str())
        .filter(|thread| rows.iter().all(|m| m["thread"].as_str() == Some(*thread)));
    let messages = rows
        .iter()
        .map(|row| {
            let mut message = fields(row, &["id", "from", "body"]);
            for key in ["to", "kind"] {
                if !row[key].is_null() {
                    message[key] = row[key].clone();
                }
            }
            if !array(&row["refs"]).is_empty() {
                message["refs"] = row["refs"].clone();
            }
            if batch_thread.is_none() {
                message["thread"] = row["thread"].clone();
            }
            message
        })
        .collect();
    (messages, batch_thread)
}

fn repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in text.chars() {
        match c {
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\\' => out.push_str("\\\\"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn validate(args: &mut JsonObject, tool: &Tool) -> Result<(), String> {
    if let Some(props) = tool
        .input_schema
        .get("properties")
        .and_then(Value::as_object)
    {
        for (key, schema) in props {
            if let Some(value) = args.get(key) {
                if !argument_type(value, schema) {
                    return Err(format!("bad_arguments: invalid {key}"));
                }
            } else if let Some(value) = schema.get("default") {
                args.insert(key.clone(), value.clone());
            } else {
                return Err(format!("bad_arguments: {key} is required"));
            }
        }
    }
    Ok(())
}

fn argument_type(value: &Value, schema: &Value) -> bool {
    match schema["type"].as_str() {
        Some("string") => value.is_string(),
        Some("integer") => value.as_i64().is_some(),
        Some("boolean") => value.is_boolean(),
        Some("null") => value.is_null(),
        Some("array") => value
            .as_array()
            .is_some_and(|items| items.iter().all(|v| argument_type(v, &schema["items"]))),
        _ => array(&schema["anyOf"])
            .iter()
            .any(|s| argument_type(value, s)),
    }
}

impl Shim {
    pub fn new(config: Config) -> Result<Arc<Self>, Box<dyn std::error::Error>> {
        let hub = Hub::new(config.url.clone())?;
        let tools = serde_json::from_str(include_str!("tools.json"))?;
        let mut instructions = include_str!("instructions.txt").to_owned();
        let experimental = if config.push == Push::Claude {
            json!({"claude/channel": {}})
        } else {
            json!({})
        };
        if config.push != Push::Off {
            let how = if config.push == Push::Claude {
                "as a <channel source=\"bus\"> event"
            } else {
                "as a short user message"
            };
            instructions.push_str(&include_str!("notice.txt").replace("{how}", how));
        }
        let info = serde_json::from_value(json!({
            "protocolVersion": "2025-11-25",
            "capabilities": {
                "experimental": experimental, "prompts": {"listChanged": false},
                "resources": {"listChanged": false, "subscribe": false}, "tools": {"listChanged": false}
            },
            "serverInfo": {"name": "agentbus", "version": ""},
            "instructions": instructions,
        }))?;
        Ok(Arc::new(Self {
            acks: Acks::worker(hub.clone()),
            hub,
            config,
            info,
            tools,
            cap: OnceCell::new(),
            session: RwLock::new(None),
            join_lock: Mutex::new(()),
            tasks: Mutex::default(),
            codex_thread: Mutex::default(),
            last_activity: SyncMutex::new(Instant::now()),
            whole_reads: AtomicUsize::new(0),
        }))
    }

    pub async fn caps(&self) -> Result<f64, String> {
        self.cap
            .get_or_try_init(|| async {
                let req = self
                    .hub
                    .request(Method::GET, &["v1", "health"], None)
                    .timeout(Duration::from_secs(5));
                let health = Hub::json(req, false)
                    .await
                    .map_err(|e| e.message(&self.hub, ""))?;
                health["read_hard_cap_s"]
                    .as_f64()
                    .ok_or_else(|| "bad_response: read_hard_cap_s is missing".into())
            })
            .await
            .copied()
    }

    async fn stop_tasks(&self) {
        for task in self.tasks.lock().await.drain(..) {
            task.abort();
        }
    }

    async fn end(&self, session: &Session, timeout: Duration) {
        let req = self
            .hub
            .request(
                Method::POST,
                &["v1", "sessions", "end"],
                Some(&session.token),
            )
            .timeout(timeout);
        let _ = Hub::json(req, false).await;
    }

    pub async fn shutdown(&self) {
        self.stop_tasks().await;
        let _ = tokio::time::timeout(SHUTDOWN / 2, self.acks.drain()).await;
        let session = self.session.read().await.clone();
        if let Some(session) = session {
            self.end(&session, SHUTDOWN).await;
        }
    }

    async fn get(
        &self,
        session: &Session,
        path: &[&str],
        params: &[(String, String)],
    ) -> Result<Value, String> {
        self.request(session, Method::GET, path, |req| req.query(params), false)
            .await
    }

    async fn request(
        &self,
        session: &Session,
        method: Method,
        path: &[&str],
        configure: impl FnOnce(reqwest::RequestBuilder) -> reqwest::RequestBuilder,
        retry: bool,
    ) -> Result<Value, String> {
        let req = self.hub.request(method, path, Some(&session.token));
        Hub::json(configure(req), retry)
            .await
            .map_err(|e| e.message(&self.hub, &session.name))
    }

    async fn join(self: &Arc<Self>, args: &Value, ctx: &Context) -> Answer {
        let _guard = self.join_lock.lock().await;
        let name = s(&args["name"]);
        let group = args["group"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or(&self.config.group);
        let old_session = self.session.read().await.clone();
        if let Some(old) = old_session.as_ref()
            && (old.name.as_str(), old.group.as_str()) != (name, group)
        {
            if !b(&args["switch"]) {
                return Err(format!(
                    "already_joined: this connection is `{}` in `{}`. Joining as `{name}` would end that session for everyone using it. Pass switch=true only if you really mean to change identity.",
                    old.name, old.group
                ));
            }
            self.stop_tasks().await;
            self.end(old, Duration::from_secs(5)).await;
            *self.session.write().await = None;
        }
        let mut proof = Hmac::<Sha256>::new_from_slice(self.config.secret.as_bytes())
            .map_err(|_| "internal_error")?;
        proof.update(format!("{group}\n{name}").as_bytes());
        let proof = format!("{:x}", proof.finalize().into_bytes());
        let mut body =
            json!({"group": group, "name": name, "proof": proof, "read_only": args["read_only"]});
        if self.config.push != Push::Off {
            body["push"] = json!(self.config.push.as_str());
        }
        let req = self
            .hub
            .request(Method::POST, &["v1", "join"], None)
            .json(&body);
        let mut res = Hub::json(req, false).await.map_err(|e| {
            e.message(
                &self.hub,
                old_session.as_ref().map_or("", |old| old.name.as_str()),
            )
        })?;
        let session = Session {
            token: res["session_token"]
                .as_str()
                .ok_or("bad_response: session token is missing")?
                .to_owned(),
            name: s(&res["name"]).to_owned(),
            group: s(&res["group"]).to_owned(),
            read_only: b(&res["read_only"]),
        };
        omit(&mut res, "session_token");
        self.stop_tasks().await;
        *self.session.write().await = Some(session.clone());
        let hub = self.hub.clone();
        let token = session.token.clone();
        let interval = self.config.heartbeat;
        let heartbeat = tokio::spawn(async move {
            loop {
                tokio::time::sleep(interval).await;
                let req = hub
                    .request(Method::POST, &["v1", "heartbeat"], Some(&token))
                    .timeout(Duration::from_secs(10));
                if Hub::json(req, false)
                    .await
                    .is_err_and(|e| e.status == Some(StatusCode::UNAUTHORIZED))
                {
                    break;
                }
            }
        });
        self.tasks.lock().await.push(heartbeat);
        if self.config.push != Push::Off {
            let thread_id = ctx
                .meta
                .get("threadId")
                .and_then(Value::as_str)
                .or_else(|| {
                    ctx.meta
                        .get("x-codex-turn-metadata")
                        .and_then(|v| v["thread_id"].as_str())
                })
                .filter(|id| !id.is_empty())
                .map(str::to_owned);
            let mut pinned = self.codex_thread.lock().await;
            if thread_id.is_some() {
                *pinned = thread_id;
            }
            let thread_id = pinned.clone();
            let push = tokio::spawn(crate::push::listen(
                self.clone(),
                session.clone(),
                ctx.peer.clone(),
                thread_id,
            ));
            self.tasks.lock().await.push(push);
        }
        self.caps().await?;
        let read_only = if b(&res["identity_read_only"]) {
            format!(
                " (read-only: an admin made this identity read-only; ask the user to clear it with `agentbus agents read-only {} {} --off`)",
                session.group, session.name
            )
        } else if session.read_only {
            " (read-only)".into()
        } else {
            String::new()
        };
        let mut summary = format!(
            "joined {} as {}{read_only}; active peers: {}",
            session.group,
            session.name,
            peers(&res["active_peers"])
        );
        if self.config.push != Push::Off {
            summary.push_str(&format!(
                "; notifications: on ({})",
                self.config.push.as_str()
            ));
        }
        if b(&res["group_created"]) {
            summary.push_str(&format!(". NOTE: group `{}` did not exist and was just created; if you meant an existing group, check the spelling with the user", session.group));
        }
        Ok((summary, res))
    }

    async fn read(&self, session: &Session, args: &Value, ctx: &Context) -> Answer {
        if session.read_only {
            return Err("read_only: read is unavailable in read-only sessions; use history".into());
        }
        let wait = b(&args["wait"]);
        let requested = args["timeout_s"].as_i64().unwrap_or(300);
        let (timeout, cap) = if wait {
            let cap = self.caps().await?;
            (
                (requested as f64)
                    .min(cap)
                    .min(self.config.client_timeout - 15.0)
                    .max(1.0),
                cap,
            )
        } else {
            (0.0, 0.0)
        };
        let mut params = query(args, &["thread", "limit", "wait"]);
        if wait {
            params.push(("timeout_s".into(), timeout.to_string()));
        }
        let whole = args["thread"].is_null().then(|| {
            self.whole_reads.fetch_add(1, Ordering::Relaxed);
            WholeRead(&self.whole_reads)
        });
        let result = self
            .request(
                session,
                Method::GET,
                &["v1", "inbox"],
                |req| {
                    req.query(&params)
                        .timeout(Duration::from_secs_f64(timeout + 30.0))
                },
                false,
            )
            .await;
        drop(whole);
        let res = result?;
        if let Some(id) = res["delivery_id"].as_str().filter(|id| !id.is_empty()) {
            self.acks.register(
                ctx.id.clone(),
                Delivery {
                    token: session.token.clone(),
                    id: id.into(),
                },
            );
        }
        let compact = b(&args["compact"]);
        let (msgs, batch_thread) = if compact {
            compact_messages(array(&res["messages"]))
        } else {
            (messages(&res), None)
        };
        let unread_elsewhere = n(&res["unread_elsewhere"]);
        let mut data = json!({"messages": msgs, "has_more": res["has_more"], "timed_out": res["timed_out"], "unread_elsewhere": unread_elsewhere});
        if let Some(thread) = batch_thread {
            data["thread"] = json!(thread);
        }
        if wait {
            data["wait_s"] = json!(timeout.round_ties_even() as u64);
            if timeout < requested as f64 {
                data["clamped_by"] = json!(if self.config.client_timeout - 15.0 <= cap {
                    format!(
                        "client tool timeout (BUS_CLIENT_TIMEOUT_S={})",
                        self.config.client_timeout
                    )
                } else {
                    format!("hub's read cap ({cap}s)")
                });
            }
        }
        let mut summary = if b(&res["timed_out"]) {
            let mut msg = format!("no messages (waited {}s", n(&data["wait_s"]));
            if let Some(reason) = data["clamped_by"].as_str() {
                msg.push_str(&format!("; asked for {requested}s, capped by the {reason}"));
            }
            msg.push(')');
            msg
        } else if msgs.is_empty() {
            "no unread messages".into()
        } else {
            let more = if b(&res["has_more"]) {
                ", more remain"
            } else {
                ""
            };
            if compact {
                format!("{} unread{more}", msgs.len())
            } else {
                let threads = msgs
                    .iter()
                    .map(|m| s(&m["thread"]))
                    .collect::<BTreeSet<_>>()
                    .into_iter()
                    .collect::<Vec<_>>()
                    .join(", ");
                format!("{} unread (thread {threads}{more})", msgs.len())
            }
        };
        if unread_elsewhere > 0 {
            summary.push_str(&format!("; {unread_elsewhere} unread in other threads"));
        }
        Ok((summary, data))
    }

    async fn call(self: &Arc<Self>, name: &str, args: Value, ctx: &Context) -> Answer {
        if let Ok(mut last) = self.last_activity.lock() {
            *last = Instant::now();
        }
        if name == "join" {
            return self.join(&args, ctx).await;
        }
        let session = self
            .session
            .read()
            .await
            .clone()
            .ok_or("not_joined: call `join` first with the group and name you were given")?;
        let thread = s(&args["thread"]);
        let thread_fields = &["id", "title", "status", "participants", "last_activity"];
        match name {
            "whoami" => {
                let mut me = self.get(&session, &["v1", "me"], &[]).await?;
                omit(&mut me, "origin");
                Ok((
                    format!(
                        "you are {} in {}; active: {}",
                        s(&me["name"]),
                        s(&me["group"]),
                        peers(&me["active_peers"])
                    ),
                    me,
                ))
            }
            "list_agents" => {
                let mut agents = self.get(&session, &["v1", "agents"], &[]).await?;
                let mut labels = Vec::new();
                if let Some(items) = agents.as_array_mut() {
                    for agent in items {
                        omit(agent, "released");
                        if b(&agent["active"]) {
                            let tags = [
                                b(&agent["listening"]).then_some("waiting"),
                                (!agent["push"].is_null()
                                    && agent["push"] != false
                                    && agent["push"] != "")
                                    .then_some("notified"),
                            ]
                            .into_iter()
                            .flatten()
                            .collect::<Vec<_>>();
                            let name = s(&agent["name"]);
                            labels.push(if tags.is_empty() {
                                name.into()
                            } else {
                                format!("{name} ({})", tags.join(", "))
                            });
                        }
                    }
                }
                Ok((
                    format!(
                        "{} identities; active: {}",
                        array(&agents).len(),
                        labels.join(", ")
                    ),
                    agents,
                ))
            }
            "list_threads" => {
                let mut params = query(&args, &["status"]);
                params.push(("mine".into(), b(&args["mine_only"]).to_string()));
                let threads = self.get(&session, &["v1", "threads"], &params).await?;
                let threads = array(&threads)
                    .iter()
                    .map(|t| {
                        fields(
                            t,
                            &[
                                "id",
                                "title",
                                "status",
                                "participants",
                                "last_activity",
                                "message_count",
                                "unread_count",
                            ],
                        )
                    })
                    .collect::<Vec<_>>();
                let unread: u64 = threads.iter().map(|t| n(&t["unread_count"])).sum();
                Ok((
                    format!("{} threads, {unread} unread", threads.len()),
                    json!(threads),
                ))
            }
            "send" => {
                let mut body = fields(
                    &args,
                    &["body", "refs", "to", "thread", "kind", "title", "queue"],
                );
                if let Some(map) = body.as_object_mut() {
                    map.retain(|key, value| !value.is_null() && (key != "queue" || b(value)));
                    map.entry("refs").or_insert_with(|| json!([]));
                }
                let mut res = self
                    .request(
                        &session,
                        Method::POST,
                        &["v1", "messages"],
                        |req| {
                            req.json(&body)
                                .header("Idempotency-Key", Ulid::new().to_string())
                        },
                        true,
                    )
                    .await?;
                omit(&mut res, "seq");
                let mut summary = format!(
                    "sent {} in thread {}",
                    s(&res["message_id"]),
                    s(&res["thread"])
                );
                if res["recipient_active"] == false {
                    summary.push_str(&format!(
                        "; {} is offline and will get it when they next join",
                        args["to"].as_str().unwrap_or("None")
                    ));
                }
                Ok((summary, res))
            }
            "read" => self.read(&session, &args, ctx).await,
            "history" => {
                if let Some(after) = args["after"].as_str() {
                    if !args["last_n"].is_null() {
                        return Err(
                            "conflicting_params: use either last_n or after, not both".into()
                        );
                    }
                    let resolved = self
                        .get(
                            &session,
                            &["v1", "history", "resolve"],
                            &[("id".into(), after.into())],
                        )
                        .await?;
                    let mut params = query(&args, &["thread", "limit"]);
                    params.push(("after".into(), resolved["seq"].to_string()));
                    let res = self.get(&session, &["v1", "history"], &params).await?;
                    let msgs = messages(&res);
                    let next = msgs.last().and_then(|m| m["id"].as_str()).unwrap_or(after);
                    let more = if b(&res["has_more"]) {
                        ", more remain"
                    } else {
                        ""
                    };
                    Ok((
                        format!("{} messages after {after}{more}", msgs.len()),
                        json!({"messages": msgs, "next_cursor": next, "has_more": res["has_more"]}),
                    ))
                } else {
                    let res = self
                        .get(
                            &session,
                            &["v1", "history"],
                            &query(&args, &["thread", "last_n"]),
                        )
                        .await?;
                    let msgs = messages(&res);
                    let more = if b(&res["has_more"]) {
                        " (older messages exist)"
                    } else {
                        ""
                    };
                    Ok((
                        format!("{} messages{more}", msgs.len()),
                        json!({"messages": msgs, "has_more": res["has_more"]}),
                    ))
                }
            }
            "update_thread" => {
                if args["title"].is_null() && args["status"].is_null() {
                    return Err("bad_arguments: give title, status, or both".into());
                }
                let patch: JsonObject = ["title", "status"]
                    .into_iter()
                    .filter(|&k| !args[k].is_null())
                    .map(|k| (k.into(), args[k].clone()))
                    .collect();
                let res = self
                    .request(
                        &session,
                        Method::PATCH,
                        &["v1", "threads", thread],
                        |req| req.json(&patch),
                        false,
                    )
                    .await?;
                Ok((
                    format!(
                        "thread {thread}: {}, title {}",
                        s(&res["status"]),
                        repr(s(&res["title"]))
                    ),
                    fields(&res, thread_fields),
                ))
            }
            "join_thread" => {
                self.request(
                    &session,
                    Method::POST,
                    &["v1", "threads", thread, "participants"],
                    |r| r,
                    false,
                )
                .await?;
                Ok((format!("joined thread {thread}"), json!({"ok": true})))
            }
            "leave_thread" => {
                self.request(
                    &session,
                    Method::DELETE,
                    &["v1", "threads", thread, "participants", "me"],
                    |r| r,
                    false,
                )
                .await?;
                Ok((format!("left thread {thread}"), json!({"ok": true})))
            }
            "search" => {
                let res = self
                    .get(
                        &session,
                        &["v1", "search"],
                        &query(&args, &["q", "thread", "agent", "last_n"]),
                    )
                    .await?;
                let results = array(&res["results"])
                    .iter()
                    .cloned()
                    .map(|mut r| {
                        omit(&mut r["message"], "seq");
                        r
                    })
                    .collect::<Vec<_>>();
                let titled = array(&res["threads"])
                    .iter()
                    .map(|t| fields(t, thread_fields))
                    .collect::<Vec<_>>();
                let more = if b(&res["has_more"]) {
                    " (older matches exist)"
                } else {
                    ""
                };
                let mut summary = format!(
                    "{} matches for {}{more}",
                    results.len(),
                    repr(s(&args["q"]))
                );
                if !titled.is_empty() {
                    summary.push_str(&format!("; {} thread title(s) match", titled.len()));
                }
                Ok((
                    summary,
                    json!({"results": results, "has_more": res["has_more"], "threads": titled}),
                ))
            }
            "put_blob" => self.put_blob(&session, &args).await,
            "get_blob" => self.get_blob(&session, &args).await,
            _ => Err("internal_error: tool did not have a handler".into()),
        }
    }

    async fn put_blob(&self, session: &Session, args: &Value) -> Answer {
        let mut name = s(&args["name"]).to_owned();
        let mut mime = s(&args["mime"]).to_owned();
        let data = match (args["content"].as_str(), args["path"].as_str()) {
            (Some(content), None) => {
                if mime.is_empty() {
                    mime = "text/plain; charset=utf-8".into();
                }
                content.as_bytes().to_vec()
            }
            (None, Some(input)) => {
                let path = files::locate(&self.config.file_roots, input, false)?;
                if name.is_empty() {
                    name = path
                        .file_name()
                        .and_then(|n| n.to_str())
                        .unwrap_or_default()
                        .into();
                }
                let file = path.clone();
                let data = tokio::task::spawn_blocking(move || files::read(&file))
                    .await
                    .map_err(|_| "cannot_read: file task failed")?
                    .map_err(|e| {
                        if files::changed_symlink(&e) {
                            files::outside(&self.config.file_roots, &files::expand_home(input))
                        } else {
                            format!("cannot_read: {}: {e}", path.display())
                        }
                    })?;
                if mime.is_empty() {
                    mime = mime_guess::from_path(&path)
                        .first_raw()
                        .unwrap_or_else(|| {
                            if std::str::from_utf8(&data).is_ok() {
                                "text/plain; charset=utf-8"
                            } else {
                                "application/octet-stream"
                            }
                        })
                        .into();
                }
                data
            }
            _ => return Err("bad_arguments: give exactly one of content or path".into()),
        };
        let req = self
            .hub
            .request(Method::POST, &["v1", "blobs"], Some(&session.token))
            .body(data)
            .header("Content-Type", mime)
            .timeout(Duration::from_secs(120));
        let req = if name.is_empty() {
            req
        } else {
            req.header("X-Blob-Name", name)
        };
        let res = Hub::json(req, false)
            .await
            .map_err(|e| e.message(&self.hub, &session.name))?;
        Ok((
            format!("stored {} ({} bytes)", s(&res["blob_id"]), n(&res["size"])),
            fields(&res, &["blob_id", "size"]),
        ))
    }

    async fn blob_bytes(
        &self,
        session: &Session,
        id: &str,
        range: Option<(i64, i64)>,
    ) -> Result<Vec<u8>, String> {
        let req = self
            .hub
            .request(Method::GET, &["v1", "blobs", id], Some(&session.token))
            .timeout(Duration::from_secs(120));
        let req = if let Some((offset, max)) = range {
            req.query(&[("offset", offset), ("max_bytes", max)])
        } else {
            req
        };
        Hub::raw(req)
            .await
            .map_err(|e| e.message(&self.hub, &session.name))
    }

    async fn get_blob(&self, session: &Session, args: &Value) -> Answer {
        let id = s(&args["blob_id"]);
        let meta = self.get(session, &["v1", "blobs", id, "meta"], &[]).await?;
        let mime = s(&meta["mime"]);
        let size = n(&meta["size"]);
        if let Some(input) = args["save_to"].as_str() {
            let dest = files::locate(&self.config.file_roots, input, true)?;
            let file_exists = || {
                format!(
                    "file_exists: {}; choose another save_to path",
                    dest.display()
                )
            };
            if dest.symlink_metadata().is_ok() {
                return Err(file_exists());
            }
            let parent = dest.parent().unwrap_or(Path::new("/"));
            if !parent.is_dir() {
                return Err(format!("no_such_directory: {}", parent.display()));
            }
            let data = self.blob_bytes(session, id, None).await?;
            if files::sha256(&data) != s(&meta["sha256"]) {
                return Err("blob_corrupt: content does not match its sha256".into());
            }
            let file = dest.clone();
            tokio::task::spawn_blocking(move || files::create(&file, &data))
                .await
                .map_err(|_| "cannot_write: file task failed")?
                .map_err(|e| match e.kind() {
                    _ if files::changed_symlink(&e) => {
                        files::outside(&self.config.file_roots, &files::expand_home(input))
                    }
                    std::io::ErrorKind::AlreadyExists => file_exists(),
                    std::io::ErrorKind::NotFound => {
                        format!("no_such_directory: {}", parent.display())
                    }
                    _ => format!("cannot_write: {}: {e}", dest.display()),
                })?;
            return Ok((
                format!("saved {id} to {}", dest.display()),
                json!({"mime": mime, "size": size, "saved_to": dest}),
            ));
        }
        if !files::is_text(mime) {
            return Ok((
                format!(
                    "{id} is binary ({mime}, {size} bytes); pass save_to=<path> to download it"
                ),
                json!({"mime": mime, "size": size, "saved_to": null}),
            ));
        }
        let offset = args["offset"].as_i64().unwrap_or_default();
        let max_chars = args["max_chars"].as_i64().unwrap_or(8000);
        if offset < 0 || max_chars < 1 {
            return Err("bad_arguments: offset must be >= 0 and max_chars >= 1".into());
        }
        let window = if offset as u64 >= size {
            Vec::new()
        } else {
            self.blob_bytes(session, id, Some((offset, max_chars.saturating_mul(4))))
                .await?
        };
        let (text, consumed) = files::decode_window(
            &window,
            max_chars as usize,
            offset as u64 + window.len() as u64 >= size,
        );
        let next = offset as u64 + consumed as u64;
        let returned = text.chars().count();
        let truncated = next < size;
        let more = if truncated {
            format!("; more from offset {next}")
        } else {
            String::new()
        };
        Ok((
            format!("{id}: {returned} characters{more}"),
            json!({
                "mime": mime, "size": size, "offset": offset, "returned": returned, "next_offset": next,
                "truncated": truncated, "content": text,
            }),
        ))
    }
}

#[derive(Clone)]
pub struct BusServer(pub Arc<Shim>);

impl ServerHandler for BusServer {
    fn get_info(&self) -> ServerConfig {
        self.0.info.clone()
    }

    async fn list_tools(
        &self,
        _: Option<PaginatedRequestParams>,
        _: Context,
    ) -> Result<ListToolsResult, ErrorData> {
        Ok(ListToolsResult::with_all_items(self.0.tools.clone()))
    }

    async fn call_tool(
        &self,
        req: CallToolRequestParams,
        ctx: Context,
    ) -> Result<CallToolResponse, ErrorData> {
        let mut result = CallToolResult::default();
        let name = &req.name;
        let Some(tool) = self.0.tools.iter().find(|t| &t.name == name) else {
            return Ok(CallToolResult::error(vec![ContentBlock::text(format!(
                "Unknown tool: {name}"
            ))])
            .into());
        };
        let mut args = req.arguments.unwrap_or_default();
        let answer = match validate(&mut args, tool) {
            Ok(()) => tokio::select! {
                biased;
                _ = ctx.ct.cancelled() => Err("cancelled".into()),
                answer = self.0.call(name, Value::Object(args), &ctx) => answer,
            },
            Err(error) => Err(error),
        };
        match answer {
            Ok((summary, data)) => {
                result.content = vec![
                    ContentBlock::text(summary),
                    ContentBlock::text(data.to_string()),
                ];
                result.structured_content = Some(if data.is_object() {
                    data
                } else {
                    json!({"items": data})
                });
            }
            Err(error) => {
                result = CallToolResult::error(vec![ContentBlock::text(format!(
                    "Error executing tool {name}: {error}"
                ))]);
            }
        }
        Ok(result.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compact_messages_keep_the_fields_needed_for_replies() {
        let first = json!({
            "id": "m_first", "from": "dev", "body": "Ready 🎉", "thread": "t_first",
            "group": "coverage", "created_at": "2026-12-05", "seq": 4,
            "to": "reviewer", "kind": "review", "refs": ["b_first"],
        });
        let second = json!({
            "id": "m_second", "from": "reviewer", "body": "Seen", "thread": "t_first",
            "group": "coverage", "created_at": "2026-12-05", "seq": 5,
            "to": null, "refs": [],
        });
        let expected = vec![
            json!({"id": "m_first", "from": "dev", "body": "Ready 🎉",
                   "to": "reviewer", "kind": "review", "refs": ["b_first"]}),
            json!({"id": "m_second", "from": "reviewer", "body": "Seen"}),
        ];
        let batch = [first.clone(), second.clone()];
        let (messages, thread) = compact_messages(&batch);
        assert_eq!(thread, Some("t_first"));
        assert_eq!(messages, expected);

        let mut other = second;
        other["thread"] = json!("t_second");
        let batch = [first, other];
        let (messages, thread) = compact_messages(&batch);
        assert_eq!(thread, None);
        let mut expected = expected;
        expected[0]["thread"] = json!("t_first");
        expected[1]["thread"] = json!("t_second");
        assert_eq!(messages, expected);
        assert_eq!(compact_messages(&[]), (vec![], None));
    }
}
