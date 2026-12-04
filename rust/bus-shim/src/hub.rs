use std::{env, fs, path::PathBuf, time::Duration};

use reqwest::{Client, Method, Response, StatusCode, Url};
use serde_json::Value;

pub const SHUTDOWN: Duration = Duration::from_millis(250);

#[derive(Clone, Copy, PartialEq)]
pub enum Push {
    Off,
    Claude,
    Codex,
}

impl Push {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Claude => "claude",
            Self::Codex => "codex",
        }
    }
}

pub struct Config {
    pub url: Url,
    pub secret: String,
    pub group: String,
    pub heartbeat: Duration,
    pub client_timeout: f64,
    pub push: Push,
    pub push_interval: Duration,
    pub push_quiet: Duration,
    pub codex_bin: String,
    pub file_roots: Vec<PathBuf>,
}

impl Config {
    pub fn load() -> Result<Self, String> {
        let get = |name, default: &str| {
            env::var(name)
                .ok()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| default.to_owned())
        };
        let num = |key, default: f64| -> Result<f64, String> {
            let raw = get(key, "");
            if raw.is_empty() {
                return Ok(default);
            }
            let value = raw
                .trim()
                .parse::<f64>()
                .map_err(|_| format!("{key} must be a number"))?;
            if value > 0.0 && Duration::try_from_secs_f64(value).is_ok() {
                Ok(value)
            } else {
                Err(format!("{key} must be a positive finite number"))
            }
        };
        let secret = get("BUS_SECRET", "");
        if secret.chars().count() < 32 {
            return Err("BUS_SECRET is required and must be at least 32 characters (generate one with `agentbus secret new`)".into());
        }
        let push = match get("BUS_PUSH", "off").trim().to_lowercase().as_str() {
            "off" => Push::Off,
            "claude" => Push::Claude,
            "codex" => Push::Codex,
            _ => return Err("BUS_PUSH must be off, claude or codex".into()),
        };
        let raw_url = get("BUS_URL", "http://127.0.0.1:8765");
        let url = Url::parse(&format!("{}/", raw_url.trim_end_matches('/')))
            .map_err(|_| "BUS_URL must be an HTTP(S) URL")?;
        if !matches!(url.scheme(), "http" | "https")
            || !url.username().is_empty()
            || url.password().is_some()
            || url.query().is_some()
            || url.fragment().is_some()
        {
            return Err(
                "BUS_URL must be an HTTP(S) URL without credentials, queries or fragments".into(),
            );
        }
        let roots = match env::var_os("BUS_FILE_ROOTS") {
            Some(raw) => env::split_paths(&raw)
                .filter_map(|path| {
                    let p = path.to_str()?.trim();
                    (!p.is_empty()).then(|| crate::files::expand_home(p))
                })
                .map(|p| {
                    crate::files::resolve_missing(&p)
                        .map_err(|_| "BUS_FILE_ROOTS could not be resolved".to_owned())
                })
                .collect::<Result<Vec<_>, _>>()?,
            None => vec![
                env::current_dir()
                    .and_then(fs::canonicalize)
                    .map_err(|_| "cannot resolve current directory")?,
            ],
        };
        if roots.is_empty() {
            return Err(
                "BUS_FILE_ROOTS is set but empty; list the directories the bus file tools may use"
                    .into(),
            );
        }
        Ok(Self {
            url,
            secret,
            group: get("BUS_DEFAULT_GROUP", "default"),
            heartbeat: Duration::from_secs_f64(num("BUS_HEARTBEAT_S", 20.0)?),
            client_timeout: num("BUS_CLIENT_TIMEOUT_S", 60.0)?,
            push,
            push_interval: Duration::from_secs_f64(num("BUS_PUSH_INTERVAL_S", 60.0)?),
            push_quiet: Duration::from_secs_f64(num("BUS_PUSH_QUIET_S", 60.0)?),
            codex_bin: get("BUS_CODEX_BIN", "codex"),
            file_roots: roots,
        })
    }
}

#[derive(Clone)]
pub struct Hub {
    pub http: Client,
    pub url: Url,
}

pub struct Failure {
    pub status: Option<StatusCode>,
    code: String,
    detail: Value,
}

impl Failure {
    fn new(status: StatusCode, code: &str, detail: Value) -> Self {
        Self {
            status: Some(status),
            code: code.to_owned(),
            detail,
        }
    }

    fn unavailable() -> Self {
        Self {
            status: None,
            code: "hub_unreachable".into(),
            detail: Value::Null,
        }
    }

    pub fn message(&self, hub: &Hub, name: &str) -> String {
        let status = self.status.map(|s| s.as_u16()).unwrap_or_default();
        match self.code.as_str() {
            "hub_unreachable" => format!(
                "hub_unreachable: cannot reach {}; tell the user",
                hub.url.as_str().trim_end_matches('/')
            ),
            "session_replaced" => format!(
                "session_replaced: your session for `{name}` was replaced by a newer join; if this is unexpected, tell the user"
            ),
            "hub_restarting" => {
                "hub_restarting: the hub is restarting; read again in a few seconds".into()
            }
            "http_error" if status >= 500 => format!(
                "hub_unreachable: the hub didn't answer properly (HTTP {status}); try again shortly, and tell the user if it persists"
            ),
            "session_ended" => format!(
                "session_ended ({}): call `join` again, or tell the user",
                self.detail["reason"].as_str().unwrap_or("None")
            ),
            code if self.detail.is_null() => code.into(),
            code => format!(
                "{code}: {}",
                self.detail
                    .as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| self.detail.to_string())
            ),
        }
    }
}

impl Hub {
    pub fn new(url: Url) -> Result<Self, reqwest::Error> {
        let http = Client::builder()
            .timeout(Duration::from_secs(30))
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        Ok(Self { http, url })
    }

    pub fn request(
        &self,
        method: Method,
        segments: &[&str],
        token: Option<&str>,
    ) -> reqwest::RequestBuilder {
        let mut url = self.url.clone();
        if let Ok(mut path) = url.path_segments_mut() {
            path.pop_if_empty().extend(segments.iter().copied());
        }
        let request = self.http.request(method, url);
        if let Some(token) = token {
            request.bearer_auth(token)
        } else {
            request
        }
    }

    pub async fn raw(req: reqwest::RequestBuilder, retry: bool) -> Result<Response, Failure> {
        let mut delays = [200, 500, 1000].into_iter().take(if retry { 3 } else { 0 });
        let mut next = req.try_clone();
        let mut current = req;
        loop {
            let result = current.send().await;
            if result
                .as_ref()
                .is_ok_and(|r| r.status() != StatusCode::SERVICE_UNAVAILABLE)
                || next.is_none()
            {
                return Self::checked(result.map_err(|_| Failure::unavailable())?).await;
            }
            let Some(delay) = delays.next() else {
                return Self::checked(result.map_err(|_| Failure::unavailable())?).await;
            };
            tokio::time::sleep(Duration::from_millis(delay)).await;
            let Some(retry_req) = next.take() else {
                return Err(Failure::unavailable());
            };
            next = retry_req.try_clone();
            current = retry_req;
        }
    }

    async fn checked(response: Response) -> Result<Response, Failure> {
        let status = response.status();
        if status.is_client_error() || status.is_server_error() {
            let body = response.json::<Value>().await.ok();
            return Err(match body.as_ref().filter(|v| v.is_object()) {
                Some(v) => Failure::new(
                    status,
                    v["error"].as_str().unwrap_or("error"),
                    v["detail"].clone(),
                ),
                None => Failure::new(status, "http_error", Value::Null),
            });
        }
        Ok(response)
    }

    pub async fn json(req: reqwest::RequestBuilder, retry: bool) -> Result<Value, Failure> {
        let response = Self::raw(req, retry).await?;
        let status = response.status();
        response.json().await.map_err(|e| {
            if e.is_timeout() || e.is_body() {
                Failure::unavailable()
            } else {
                Failure::new(status, "bad_response", Value::Null)
            }
        })
    }
}
