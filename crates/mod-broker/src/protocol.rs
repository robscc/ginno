//! Wire protocol shared by every link of the mods bus (Python↔broker and
//! broker↔runner): newline-delimited JSON frames, semantically identical on
//! both links so a single codec serves both (design §6.1).
//!
//! Frame kinds:
//! - `call`       request-response (`$` op, or a meta call such as `hello` /
//!                `hooks-registered` routed by `ns`)
//! - `result`     response to a call: `{ok:true,value}` or `{ok:false,code,message}`
//! - `event`      hook dispatch (broker→runner) and engine event raise (Python→broker);
//!                both carry `invocation`/`deadlineMs` and expect a `result`
//! - `next`       runner→broker: hand the input to the chain beneath one hook
//! - `catch-call` broker→runner: run a failed hook's `.catch` handler
//! - `notify`     one-way (bands/toasts/status/reports/ping)
//!
//! The handshake frames of design §6.2 are served as calls: Python sends
//! `hello{role:"runtime",token,config}` (accepted either as `kind:"hello"` or
//! `call{ns:"broker",method:"hello"}`) and the broker answers with the
//! `ready{mods:[...]}` payload; a runner reports
//! `call{ns:"runner",method:"hooks-registered"}` and gets `start` back.
//!
//! Runner-side conventions the broker relies on (runner-dev, keep in sync):
//! - A hook's answer to its `event` frame: `result{ok:true,value}` with an
//!   object or `null` (null is a legal answer); `ok:false,code:"no-result"`
//!   when the hook returned undefined/non-object; `ok:false,code:"hook-throw"`
//!   with the error message otherwise. When `next()` rejected with a protocol
//!   error and the hook rethrows it, the runner repeats that error's code and
//!   message verbatim — the broker matches beneath failures by it.
//! - A `next` frame is answered by the broker with the beneath result
//!   (`ok:true,value`; an abandoned hook gets `ok:true` with no value, i.e.
//!   undefined; swapping the tool on `tool.call` is refused with
//!   `code:"rewrite-refused"`; a beneath failure is `ok:false` with the
//!   failure's code/message). Arg rewrites pass through — the engine
//!   re-walks the permission policy (design §15.5 P1).
//! - Every `$` call carries `invocation` (and `session`/`mod`) so the broker
//!   can pause that hook's budget while it works — except `clock.sleep`,
//!   which counts as the hook's own time. Denials come back as
//!   `code:"denied"`, unimplemented ops as `code:"no-implementation"`.
//!   `$.ui.ask` parks with the broker until the runtime answers via
//!   `call{ns:"broker", method:"answer", args:{id, value}}`; a runtime
//!   disconnect or the 60 s cap settles it with `code:"error"`.
//! - Serialized band trees carry Button ids as `<mod>:a<N>` (runner-minted,
//!   deterministic per drawing, so an unchanged tree keeps its generation).
//! - The runner sends a `ping` notify at least every 5 s; 15 s of silence
//!   marks it dead. A `hook-timeout` notify tells it to stop waiting on an
//!   abandoned hook (late `next` answers undefined).

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

/// Protocol version. P0 pins semantics to Claude Code 2.1.289 (`v` is echoed
/// on every frame; a mismatch is a hard error at handshake time).
pub const PROTOCOL_VERSION: u64 = 1;

/// Error codes carried on failed `result` frames.
pub const CODE_DENIED: &str = "denied";
pub const CODE_NO_IMPLEMENTATION: &str = "no-implementation";
pub const CODE_NOT_FOUND: &str = "not-found";
pub const CODE_HOOK_FAILED: &str = "hook-failed";
pub const CODE_RUNNER_DEAD: &str = "runner-dead";
pub const CODE_ERROR: &str = "error";

/// Largest file `$.fs` reads or writes, Claude Code's own limit.
pub const FS_MAX_BYTES: usize = 4 * 1024 * 1024;
/// Largest response body `$.http.fetch` returns.
pub const HTTP_MAX_BYTES: usize = 4 * 1024 * 1024;
/// Largest stdout or stderr `$.process.run` keeps.
pub const PROCESS_OUTPUT_MAX_BYTES: usize = 1024 * 1024;

/// One wire frame. Field names match the design verbatim (`mod` is a raw
/// identifier in Rust, hence `mod_name` with a serde rename).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "kebab-case")]
pub enum Frame {
    /// A call awaiting one `result` frame with the same `id`.
    Call {
        v: u64,
        id: u64,
        ns: String,
        method: String,
        #[serde(default)]
        args: Value,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        session: Option<String>,
        #[serde(rename = "mod", default, skip_serializing_if = "Option::is_none")]
        mod_name: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        invocation: Option<String>,
        /// Extra link-specific fields (`raisedBy` on `$.tool.call` forwarding).
        #[serde(flatten, default, skip_serializing_if = "Value::is_null")]
        extra: Value,
    },
    /// Response to a call or event frame, matched by `id`.
    Result {
        v: u64,
        id: u64,
        ok: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        value: Option<Value>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        code: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        message: Option<String>,
        /// Host mode: which mod's worker the reply routes to (the classic
        /// per-process design leaves it None — the wire IS the mod).
        #[serde(rename = "mod", default, skip_serializing_if = "Option::is_none")]
        mod_name: Option<String>,
    },
    /// An event: Python→broker raises an engine event; broker→runner dispatches
    /// one hook. `payload` is the event input; `deadlineMs` is the per-hook
    /// running-time budget the broker enforces.
    Event {
        v: u64,
        id: u64,
        event: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        session: Option<String>,
        invocation: String,
        #[serde(default)]
        payload: Value,
        #[serde(
            rename = "deadlineMs",
            default,
            skip_serializing_if = "Option::is_none"
        )]
        deadline_ms: Option<u64>,
        /// Registry entry the dispatch belongs to, so a runner with several
        /// hooks on one event can tell them apart. Runners may ignore it.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        hook: Option<u64>,
        /// Host mode: target mod's worker (stamped by the sending virtual conn).
        #[serde(rename = "mod", default, skip_serializing_if = "Option::is_none")]
        mod_name: Option<String>,
    },
    /// Runner→broker: the hook passed its (possibly rewritten) input beneath.
    /// `phase:"catch"` marks a call from inside a `.catch` handler.
    Next {
        v: u64,
        id: u64,
        invocation: String,
        #[serde(default)]
        e: Value,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        phase: Option<String>,
        /// Host mode: owning mod (the JS host stamps it for routing).
        #[serde(rename = "mod", default, skip_serializing_if = "Option::is_none")]
        mod_name: Option<String>,
    },
    /// Broker→runner: run the failed hook's `.catch` handler for `invocation`.
    CatchCall {
        v: u64,
        id: u64,
        invocation: String,
        event: String,
        #[serde(default)]
        payload: Value,
        failure: HookFailure,
        #[serde(
            rename = "deadlineMs",
            default,
            skip_serializing_if = "Option::is_none"
        )]
        deadline_ms: Option<u64>,
        /// Host mode: target mod's worker (stamped by the sending virtual conn).
        #[serde(rename = "mod", default, skip_serializing_if = "Option::is_none")]
        mod_name: Option<String>,
    },
    /// One-way notification: `bands.update`, `ui.toast`, `mod.status`,
    /// `report` (diagnostics), `ping` (heartbeat).
    Notify {
        v: u64,
        method: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        session: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        mod_name: Option<String>,
        #[serde(default, skip_serializing_if = "Value::is_null")]
        args: Value,
    },
    /// Python→broker handshake (see module docs). The broker replies with a
    /// `Result` frame whose `value` is the `ready{mods:[...]}` payload.
    Hello {
        v: u64,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        id: Option<u64>,
        role: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        token: Option<String>,
        #[serde(default)]
        config: Value,
    },
    /// Broker→host: run the named mod in a fresh worker (host mode, 2026-10-21
    /// 方案 B — one Node process for all mods, per-mod worker isolates).
    LoadMod {
        v: u64,
        name: String,
        dir: String,
        #[serde(default)]
        grants: Value,
        #[serde(default)]
        config: Value,
    },
    /// Broker→host: stop the named mod's worker. The host's exit path is the
    /// `mod.exited` notify (silent for deliberate unloads).
    UnloadMod { v: u64, name: String },
}

/// How a hook failed: `throw` (any non-timeout failure) or `timeout`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HookFailure {
    pub kind: String,
    pub message: String,
}

impl HookFailure {
    pub fn throw(message: impl Into<String>) -> Self {
        Self {
            kind: "throw".into(),
            message: message.into(),
        }
    }
    pub fn timeout(limit_ms: u64) -> Self {
        Self {
            kind: "timeout".into(),
            message: format!("ran past its {limit_ms} ms limit"),
        }
    }
}

/// A failed call's payload, as the caller of a round-trip sees it.
#[derive(Debug, Clone)]
pub struct RpcError {
    pub code: String,
    pub message: String,
}

impl RpcError {
    /// Wrap a plain error string as `code:"error"`.
    pub fn new_error(message: impl Into<String>) -> Self {
        Self::new(CODE_ERROR, message)
    }

    pub fn new(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
        }
    }
    pub fn no_implementation(op: &str) -> Self {
        Self::new(
            CODE_NO_IMPLEMENTATION,
            format!("no implementation for {op}"),
        )
    }
}

impl fmt::Display for RpcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl Frame {
    pub fn version(&self) -> u64 {
        match self {
            Frame::Call { v, .. }
            | Frame::Result { v, .. }
            | Frame::Event { v, .. }
            | Frame::Next { v, .. }
            | Frame::CatchCall { v, .. }
            | Frame::Notify { v, .. }
            | Frame::Hello { v, .. }
            | Frame::LoadMod { v, .. }
            | Frame::UnloadMod { v, .. } => *v,
        }
    }

    /// The frame's request id, when it expects or carries a `result`.
    pub fn id(&self) -> Option<u64> {
        match self {
            Frame::Call { id, .. }
            | Frame::Result { id, .. }
            | Frame::Event { id, .. }
            | Frame::Next { id, .. }
            | Frame::CatchCall { id, .. } => Some(*id),
            Frame::Hello { id, .. } => *id,
            Frame::Notify { .. } | Frame::LoadMod { .. } | Frame::UnloadMod { .. } => None,
        }
    }

    pub fn encode_into(&self, out: &mut String) {
        let _ = serde_json::to_writer(WriteAdapter(out), self);
        out.push('\n');
    }
}

/// `std::fmt::Write` adapter so `serde_json::to_writer` can append to a `String`.
struct WriteAdapter<'a>(&'a mut String);

impl std::io::Write for WriteAdapter<'_> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.push_str(&String::from_utf8_lossy(buf));
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// Decode one frame from a line (without the trailing newline).
pub fn decode_line(line: &str) -> Result<Frame, String> {
    let frame: Frame = serde_json::from_str(line)
        .map_err(|e| format!("malformed frame: {e}; line: {}", truncate(line, 300)))?;
    if frame.version() != PROTOCOL_VERSION {
        return Err(format!(
            "unsupported protocol version {} (this broker speaks v{PROTOCOL_VERSION})",
            frame.version()
        ));
    }
    Ok(frame)
}

fn truncate(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

/// Build a successful `result` frame.
pub fn result_ok(id: u64, value: Value) -> Frame {
    Frame::Result {
        v: PROTOCOL_VERSION,
        id,
        ok: true,
        value: Some(value),
        code: None,
        message: None,
        mod_name: None,
    }
}

/// Build a failed `result` frame.
pub fn result_err(id: u64, code: &str, message: impl Into<String>) -> Frame {
    Frame::Result {
        v: PROTOCOL_VERSION,
        id,
        ok: false,
        value: None,
        code: Some(code.to_string()),
        message: Some(message.into()),
        mod_name: None,
    }
}

/// Line-oriented frame writer shared by every connection sink.
#[derive(Clone)]
pub struct FrameWriter {
    tx: tokio::sync::mpsc::UnboundedSender<String>,
}

impl FrameWriter {
    /// Spawn a writer task draining frames into `sink`.
    pub fn new<S>(mut sink: S) -> Self
    where
        S: tokio::io::AsyncWrite + Unpin + Send + 'static,
    {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<String>();
        tokio::spawn(async move {
            while let Some(line) = rx.recv().await {
                if tokio::io::AsyncWriteExt::write_all(&mut sink, line.as_bytes())
                    .await
                    .is_err()
                {
                    break;
                }
            }
        });
        Self { tx }
    }

    pub fn send(&self, frame: &Frame) {
        let mut line = String::new();
        frame.encode_into(&mut line);
        let _ = self.tx.send(line);
    }

    pub fn send_result(&self, id: u64, res: &Result<Value, RpcError>) {
        let frame = match res {
            Ok(value) => result_ok(id, value.clone()),
            Err(e) => result_err(id, &e.code, e.message.clone()),
        };
        self.send(&frame);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn round_trips_every_frame_kind() {
        let frames = vec![
            json!({"v":1,"kind":"call","id":42,"ns":"fs","method":"read","args":{"path":"./x.py"},"session":"s1","mod":"token-weather"}),
            json!({"v":1,"kind":"result","id":42,"ok":true,"value":"<content>"}),
            json!({"v":1,"kind":"result","id":42,"ok":false,"code":"denied","message":"no"}),
            json!({"v":1,"kind":"event","id":7,"event":"tool.call","session":"s1","invocation":"i-17","payload":{"tool":"Bash"},"deadlineMs":10000}),
            json!({"v":1,"kind":"next","id":8,"invocation":"i-17","e":{"tool":"Bash"}}),
            json!({"v":1,"kind":"catch-call","id":9,"invocation":"i-17","event":"tool.call","payload":{},"failure":{"kind":"throw","message":"Error: boom"}}),
            json!({"v":1,"kind":"notify","method":"bands.update","session":"s1","args":{"generation":3,"tree":[]}}),
            json!({"v":1,"kind":"hello","id":1,"role":"runtime","token":"t","config":{}}),
        ];
        for expected in frames {
            let mut line = String::new();
            Frame::Event {
                v: 1,
                id: 0,
                event: String::new(),
                session: None,
                invocation: String::new(),
                payload: Value::Null,
                deadline_ms: None,
                hook: None,
                mod_name: None,
            }
            .encode_into(&mut line); // warm path check only
            let text = serde_json::to_string(&expected).unwrap();
            let frame = decode_line(&text).unwrap_or_else(|e| panic!("{e}"));
            let mut out = String::new();
            frame.encode_into(&mut out);
            let round: Value = serde_json::from_str(out.trim()).unwrap();
            assert_eq!(round, expected, "frame did not round-trip");
        }
    }

    #[test]
    fn decodes_design_examples_verbatim() {
        // The exact frames printed in design §6.1 must decode — and land in
        // the right fields (a bare `is_ok()` passes even when `session` or
        // `deadlineMs` silently fall back to their defaults).
        let Frame::Call { id, ns, method, args, session, mod_name, .. } =
            decode_line(r#"{"v":1,"id":42,"kind":"call","ns":"fs","method":"read","args":{"path":"./x.py"},"session":"s1","mod":"token-weather"}"#)
                .expect("call frame")
        else {
            panic!("design call frame must decode as a Call");
        };
        assert_eq!((id, ns.as_str(), method.as_str()), (42, "fs", "read"));
        assert_eq!(args, json!({"path": "./x.py"}));
        assert_eq!(session.as_deref(), Some("s1"));
        assert_eq!(mod_name.as_deref(), Some("token-weather"));

        let Frame::Result { id, ok, value, .. } =
            decode_line(r#"{"v":1,"id":42,"kind":"result","ok":true,"value":"<content>"}"#)
                .expect("result frame")
        else {
            panic!("design result frame must decode as a Result");
        };
        assert_eq!((id, ok), (42, true));
        assert_eq!(value, Some(json!("<content>")));

        let Frame::Event { id, event, session, invocation, payload, deadline_ms, .. } =
            decode_line(r#"{"v":1,"kind":"event","event":"tool.call","session":"s1","invocation":"i-17","payload":{},"deadlineMs":10000,"id":1}"#)
                .expect("event frame")
        else {
            panic!("design event frame must decode as an Event");
        };
        assert_eq!(
            (id, event.as_str(), invocation.as_str()),
            (1, "tool.call", "i-17")
        );
        assert_eq!(session.as_deref(), Some("s1"));
        assert_eq!(payload, json!({}));
        assert_eq!(deadline_ms, Some(10_000));

        let Frame::Next {
            id, invocation, e, ..
        } = decode_line(r#"{"v":1,"kind":"next","invocation":"i-17","e":{},"id":2}"#)
            .expect("next frame")
        else {
            panic!("design next frame must decode as a Next");
        };
        assert_eq!((id, invocation.as_str(), e), (2, "i-17", json!({})));

        let Frame::CatchCall { id, invocation, event, failure, .. } = decode_line(
            r#"{"v":1,"kind":"catch-call","invocation":"i-17","id":3,"event":"e","payload":{},"failure":{"kind":"throw","message":"m"}}"#,
        )
        .expect("catch-call frame")
        else {
            panic!("design catch-call frame must decode as a CatchCall");
        };
        assert_eq!((id, invocation.as_str(), event.as_str()), (3, "i-17", "e"));
        assert_eq!(
            (failure.kind.as_str(), failure.message.as_str()),
            ("throw", "m")
        );

        let Frame::Notify {
            method,
            session,
            args,
            ..
        } = decode_line(
            r#"{"v":1,"kind":"notify","method":"bands.update","session":"s1","args":{},"mod":"m"}"#,
        )
        .expect("notify frame")
        else {
            panic!("design notify frame must decode as a Notify");
        };
        assert_eq!(
            (method.as_str(), session.as_deref(), args),
            ("bands.update", Some("s1"), json!({}))
        );
    }

    #[test]
    fn rejects_wrong_version() {
        assert!(decode_line(r#"{"v":2,"kind":"notify","method":"x"}"#).is_err());
    }
}
