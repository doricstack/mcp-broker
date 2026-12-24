use std::collections::HashMap;
use std::env;
use std::fs::File;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

// Matches DEFAULT_SOCKET_MAX_RESPONSE_BYTES in src/mcp_broker/schema.py (32 MiB).
const MAX_FRAME_BYTES: usize = 33_554_432;
// Bounds elicitation reply / EOF writes so a stalled daemon cannot block stdio.
const ELICITATION_WRITE_TIMEOUT: Duration = Duration::from_secs(30);

// ---------------------------------------------------------------------------
// Minimal RFC 8259 JSON value, parser, and compact serializer (std only)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
enum JsonValue {
    Null,
    Bool(bool),
    Number(String),
    String(String),
    Array(Vec<JsonValue>),
    Object(Vec<(String, JsonValue)>),
}

impl JsonValue {
    fn as_str(&self) -> Option<&str> {
        match self {
            JsonValue::String(s) => Some(s.as_str()),
            _ => None,
        }
    }

    fn as_object(&self) -> Option<&[(String, JsonValue)]> {
        match self {
            JsonValue::Object(entries) => Some(entries.as_slice()),
            _ => None,
        }
    }

    fn get(&self, key: &str) -> Option<&JsonValue> {
        match self {
            JsonValue::Object(entries) => {
                entries.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v)
            }
            _ => None,
        }
    }

    fn get_mut(&mut self, key: &str) -> Option<&mut JsonValue> {
        match self {
            JsonValue::Object(entries) => entries
                .iter_mut()
                .rev()
                .find(|(k, _)| k == key)
                .map(|(_, v)| v),
            _ => None,
        }
    }

    fn contains_key(&self, key: &str) -> bool {
        self.get(key).is_some()
    }

    fn insert(&mut self, key: String, value: JsonValue) {
        if let JsonValue::Object(entries) = self {
            if let Some((_, existing)) = entries.iter_mut().rev().find(|(k, _)| k == &key) {
                *existing = value;
            } else {
                entries.push((key, value));
            }
        }
    }

    fn to_compact_string(&self) -> String {
        let mut out = String::new();
        self.write_compact(&mut out);
        out
    }

    fn write_compact(&self, out: &mut String) {
        match self {
            JsonValue::Null => out.push_str("null"),
            JsonValue::Bool(true) => out.push_str("true"),
            JsonValue::Bool(false) => out.push_str("false"),
            JsonValue::Number(raw) => out.push_str(raw),
            JsonValue::String(s) => write_json_string(s, out),
            JsonValue::Array(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    item.write_compact(out);
                }
                out.push(']');
            }
            JsonValue::Object(entries) => {
                out.push('{');
                for (i, (k, v)) in entries.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write_json_string(k, out);
                    out.push(':');
                    v.write_compact(out);
                }
                out.push('}');
            }
        }
    }
}

fn write_json_string(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0C}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let code = c as u32;
                let hex = b"0123456789abcdef";
                out.push_str("\\u00");
                out.push(hex[((code >> 4) & 0xF) as usize] as char);
                out.push(hex[(code & 0xF) as usize] as char);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

struct JsonParser<'a> {
    input: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(input: &'a str) -> Self {
        Self {
            input,
            bytes: input.as_bytes(),
            pos: 0,
        }
    }

    fn parse(mut self) -> Result<JsonValue, ()> {
        self.skip_ws();
        let value = self.parse_value()?;
        self.skip_ws();
        if self.pos != self.bytes.len() {
            return Err(());
        }
        Ok(value)
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn skip_ws(&mut self) {
        while let Some(b) = self.peek() {
            if matches!(b, b' ' | b'\t' | b'\r' | b'\n') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn parse_value(&mut self) -> Result<JsonValue, ()> {
        self.skip_ws();
        match self.peek().ok_or(())? {
            b'n' => self.parse_literal(b"null", JsonValue::Null),
            b't' => self.parse_literal(b"true", JsonValue::Bool(true)),
            b'f' => self.parse_literal(b"false", JsonValue::Bool(false)),
            b'"' => self.parse_string().map(JsonValue::String),
            b'[' => self.parse_array(),
            b'{' => self.parse_object(),
            b'-' | b'0'..=b'9' => self.parse_number(),
            _ => Err(()),
        }
    }

    fn parse_literal(&mut self, expected: &[u8], value: JsonValue) -> Result<JsonValue, ()> {
        if self.bytes[self.pos..].starts_with(expected) {
            self.pos += expected.len();
            Ok(value)
        } else {
            Err(())
        }
    }

    fn parse_number(&mut self) -> Result<JsonValue, ()> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => self.pos += 1,
            Some(b'1'..=b'9') => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(()),
        }
        if self.peek() == Some(b'.') {
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(());
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(());
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        let raw = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|_| ())?;
        Ok(JsonValue::Number(raw.to_string()))
    }

    fn parse_hex4(&mut self) -> Result<u16, ()> {
        if self.pos + 4 > self.bytes.len() {
            return Err(());
        }
        let mut val: u16 = 0;
        for i in 0..4 {
            let b = self.bytes[self.pos + i];
            let digit = match b {
                b'0'..=b'9' => (b - b'0') as u16,
                b'a'..=b'f' => (b - b'a' + 10) as u16,
                b'A'..=b'F' => (b - b'A' + 10) as u16,
                _ => return Err(()),
            };
            val = (val << 4) | digit;
        }
        self.pos += 4;
        Ok(val)
    }

    fn parse_string(&mut self) -> Result<String, ()> {
        if self.peek() != Some(b'"') {
            return Err(());
        }
        self.pos += 1;
        let mut out = String::new();
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                self.pos += 1;
                return Ok(out);
            }
            if b == b'\\' {
                self.pos += 1;
                let esc = *self.bytes.get(self.pos).ok_or(())?;
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\u{08}'),
                    b'f' => out.push('\u{0C}'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        let code = self.parse_hex4()?;
                        if (0xD800..=0xDBFF).contains(&code) {
                            if self.pos + 2 > self.bytes.len()
                                || self.bytes[self.pos] != b'\\'
                                || self.bytes[self.pos + 1] != b'u'
                            {
                                return Err(());
                            }
                            self.pos += 2;
                            let low = self.parse_hex4()?;
                            if !(0xDC00..=0xDFFF).contains(&low) {
                                return Err(());
                            }
                            let cp = 0x10000
                                + (((code as u32 - 0xD800) << 10) | (low as u32 - 0xDC00));
                            let ch = char::from_u32(cp).ok_or(())?;
                            out.push(ch);
                        } else if (0xDC00..=0xDFFF).contains(&code) {
                            return Err(());
                        } else {
                            let ch = char::from_u32(code as u32).ok_or(())?;
                            out.push(ch);
                        }
                    }
                    _ => return Err(()),
                }
            } else if b < 0x20 {
                return Err(());
            } else {
                let start = self.pos;
                while self.pos < self.bytes.len() {
                    let cur = self.bytes[self.pos];
                    if cur == b'"' || cur == b'\\' || cur < 0x20 {
                        break;
                    }
                    self.pos += 1;
                }
                out.push_str(&self.input[start..self.pos]);
            }
        }
        Err(())
    }

    fn parse_array(&mut self) -> Result<JsonValue, ()> {
        self.pos += 1; // '['
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(JsonValue::Array(items));
        }
        loop {
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok(JsonValue::Array(items));
                }
                _ => return Err(()),
            }
        }
    }

    fn parse_object(&mut self) -> Result<JsonValue, ()> {
        self.pos += 1; // '{'
        let mut entries: Vec<(String, JsonValue)> = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(JsonValue::Object(entries));
        }
        loop {
            self.skip_ws();
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != Some(b':') {
                return Err(());
            }
            self.pos += 1;
            let val = self.parse_value()?;
            if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == &key) {
                *existing = val;
            } else {
                entries.push((key, val));
            }
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(JsonValue::Object(entries));
                }
                _ => return Err(()),
            }
        }
    }
}

fn parse_json_bytes(payload: &[u8]) -> Option<JsonValue> {
    let text = std::str::from_utf8(payload).ok()?;
    JsonParser::new(text).parse().ok()
}

fn encode_json_line(value: &JsonValue) -> Vec<u8> {
    let mut s = value.to_compact_string();
    s.push('\n');
    s.into_bytes()
}

// ---------------------------------------------------------------------------
// CLI argument parsing, path expansion, and session id generation
// ---------------------------------------------------------------------------

struct CliArgs {
    socket_path: PathBuf,
    profile: Option<String>,
    session_id: String,
}

fn print_usage<W: Write>(mut out: W) {
    let _ = writeln!(
        out,
        "usage: mcp-broker-client --socket-path SOCKET_PATH [--profile PROFILE] [--session-id SESSION_ID]\n\nRun the mcp-broker stdio client shim\n\noptions:\n  -h, --help                show this help message and exit\n  --socket-path SOCKET_PATH broker Unix domain socket path\n  --profile PROFILE         broker profile name\n  --session-id SESSION_ID   broker session identifier"
    );
}

fn parse_args() -> Result<Option<CliArgs>, String> {
    let mut args = env::args().skip(1);
    let mut socket_path: Option<String> = None;
    let mut profile: Option<String> = None;
    let mut session_id: Option<String> = None;

    while let Some(arg) = args.next() {
        if arg == "-h" || arg == "--help" {
            print_usage(io::stdout());
            return Ok(None);
        } else if arg == "--socket-path" {
            let val = args
                .next()
                .ok_or_else(|| "argument --socket-path: expected one argument".to_string())?;
            socket_path = Some(val);
        } else if let Some(val) = arg.strip_prefix("--socket-path=") {
            socket_path = Some(val.to_string());
        } else if arg == "--profile" {
            let val = args
                .next()
                .ok_or_else(|| "argument --profile: expected one argument".to_string())?;
            profile = Some(val);
        } else if let Some(val) = arg.strip_prefix("--profile=") {
            profile = Some(val.to_string());
        } else if arg == "--session-id" {
            let val = args
                .next()
                .ok_or_else(|| "argument --session-id: expected one argument".to_string())?;
            session_id = Some(val);
        } else if let Some(val) = arg.strip_prefix("--session-id=") {
            session_id = Some(val.to_string());
        } else {
            return Err(format!("unrecognized arguments: {}", arg));
        }
    }

    let raw_socket =
        socket_path.ok_or_else(|| "the following arguments are required: --socket-path".to_string())?;
    let expanded = expand_path(&raw_socket);
    let effective_session = match session_id {
        Some(s) if !s.is_empty() => s,
        _ => generate_uuid4_hex(),
    };

    Ok(Some(CliArgs {
        socket_path: PathBuf::from(expanded),
        profile,
        session_id: effective_session,
    }))
}

fn expand_env_vars(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'$' && i + 1 < bytes.len() {
            if bytes[i + 1] == b'{' {
                if let Some(rel_end) = input[i + 2..].find('}') {
                    let var_name = &input[i + 2..i + 2 + rel_end];
                    if !var_name.is_empty() {
                        if let Ok(val) = env::var(var_name) {
                            out.push_str(&val);
                        } else {
                            out.push_str(&input[i..i + 2 + rel_end + 1]);
                        }
                        i = i + 2 + rel_end + 1;
                        continue;
                    }
                }
            } else if bytes[i + 1].is_ascii_alphanumeric() || bytes[i + 1] == b'_' {
                let start = i + 1;
                let mut end = start;
                while end < bytes.len()
                    && (bytes[end].is_ascii_alphanumeric() || bytes[end] == b'_')
                {
                    end += 1;
                }
                let var_name = &input[start..end];
                if let Ok(val) = env::var(var_name) {
                    out.push_str(&val);
                } else {
                    out.push_str(&input[i..end]);
                }
                i = end;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn expand_path(raw: &str) -> String {
    let expanded = expand_env_vars(raw);
    if expanded == "~" {
        if let Ok(home) = env::var("HOME") {
            return home;
        }
    } else if let Some(rest) = expanded.strip_prefix("~/") {
        if let Ok(home) = env::var("HOME") {
            let trimmed = home.trim_end_matches('/');
            return format!("{}/{}", trimmed, rest);
        }
    }
    expanded
}

fn generate_uuid4_hex() -> String {
    let mut bytes = [0u8; 16];
    let filled = File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .is_ok();
    if !filled {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let pid = process::id() as u128;
        let mixed = nanos ^ (pid.wrapping_mul(0x9E37_79B9_7F4A_7C15));
        bytes = mixed.to_le_bytes();
    }
    // RFC 4122 version 4 and variant 1 bits.
    bytes[6] = (bytes[6] & 0x0F) | 0x40;
    bytes[8] = (bytes[8] & 0x3F) | 0x80;
    let hex = b"0123456789abcdef";
    let mut out = String::with_capacity(32);
    for b in bytes {
        out.push(hex[(b >> 4) as usize] as char);
        out.push(hex[(b & 0x0F) as usize] as char);
    }
    out
}

// ---------------------------------------------------------------------------
// Wire contract helpers (matching client.py + client_relay.py)
// ---------------------------------------------------------------------------

fn current_cwd_string() -> String {
    env::current_dir()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn broker_metadata(profile: Option<&str>, session_id: &str) -> JsonValue {
    let mut entries = vec![
        (
            "broker_session_id".to_string(),
            JsonValue::String(session_id.to_string()),
        ),
        (
            "broker_client_cwd".to_string(),
            JsonValue::String(current_cwd_string()),
        ),
    ];
    if let Some(p) = profile {
        entries.push(("profile".to_string(), JsonValue::String(p.to_string())));
    }
    JsonValue::Object(entries)
}

fn inject_broker_metadata(
    payload: &[u8],
    profile: Option<&str>,
    session_id: &str,
) -> Vec<u8> {
    let mut request = match parse_json_bytes(payload) {
        Some(v) => v,
        None => return payload.to_vec(),
    };
    let is_tool_method = matches!(
        request.get("method").and_then(|v| v.as_str()),
        Some("tools/list" | "tools/call")
    );
    if !is_tool_method {
        return payload.to_vec();
    }
    match request.get("params") {
        None | Some(JsonValue::Null) => {
            request.insert("params".to_string(), broker_metadata(profile, session_id));
        }
        Some(JsonValue::Object(_)) => {
            let params = request.get_mut("params").unwrap();
            if let Some(p) = profile {
                if matches!(params.get("profile"), None | Some(JsonValue::Null)) {
                    params.insert("profile".to_string(), JsonValue::String(p.to_string()));
                }
            }
            if matches!(
                params.get("broker_session_id"),
                None | Some(JsonValue::Null)
            ) {
                params.insert(
                    "broker_session_id".to_string(),
                    JsonValue::String(session_id.to_string()),
                );
            }
            if matches!(
                params.get("broker_client_cwd"),
                None | Some(JsonValue::Null)
            ) {
                params.insert(
                    "broker_client_cwd".to_string(),
                    JsonValue::String(current_cwd_string()),
                );
            }
        }
        Some(_) => return payload.to_vec(),
    }
    encode_json_line(&request)
}

fn is_jsonrpc_notification(payload: &[u8]) -> bool {
    match parse_json_bytes(payload) {
        Some(ref v @ JsonValue::Object(_)) => {
            v.get("jsonrpc").and_then(|j| j.as_str()) == Some("2.0") && !v.contains_key("id")
        }
        _ => false,
    }
}

fn read_line_bounded<R: BufRead>(reader: &mut R, max_bytes: usize) -> io::Result<Option<Vec<u8>>> {
    let mut buf = Vec::new();
    let limit = (max_bytes + 1) as u64;
    let n = reader.take(limit).read_until(b'\n', &mut buf)?;
    if n == 0 {
        return Ok(None);
    }
    if buf.len() > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Broker response exceeds message size limit",
        ));
    }
    if !buf.ends_with(b"\n") {
        return Ok(None);
    }
    Ok(Some(buf))
}

fn forward_payload(
    socket_path: &Path,
    profile: Option<&str>,
    session_id: &str,
    payload: &[u8],
) -> Result<Vec<u8>, String> {
    if !socket_path.exists() {
        return Err(format!("broker socket unavailable: {}", socket_path.display()));
    }
    let outbound = inject_broker_metadata(payload, profile, session_id);
    let mut stream = UnixStream::connect(socket_path)
        .map_err(|_| format!("broker socket unavailable: {}", socket_path.display()))?;
    stream
        .write_all(&outbound)
        .map_err(|_| format!("broker socket unavailable: {}", socket_path.display()))?;
    let mut response = Vec::new();
    let mut chunk = [0u8; 65536];
    loop {
        let n = stream
            .read(&mut chunk)
            .map_err(|_| format!("broker socket unavailable: {}", socket_path.display()))?;
        if n == 0 {
            return Ok(Vec::new());
        }
        let slice = &chunk[..n];
        let newline = slice.iter().position(|&b| b == b'\n');
        let piece = match newline {
            Some(pos) => &slice[..=pos],
            None => slice,
        };
        if response.len() + piece.len() > MAX_FRAME_BYTES {
            return Err("Broker response exceeds message size limit".to_string());
        }
        response.extend_from_slice(piece);
        if newline.is_some() {
            return Ok(response);
        }
    }
}

// ---------------------------------------------------------------------------
// Bidirectional elicitation relay
// ---------------------------------------------------------------------------

struct PendingEntry {
    conn_id: u64,
    stream: UnixStream,
    deadline: Instant,
}

struct PendingState {
    eof: bool,
    pending: HashMap<String, PendingEntry>,
}

struct RelayShared {
    socket_path: PathBuf,
    state: Mutex<PendingState>,
    output_lock: Mutex<()>,
    next_conn_id: AtomicU64,
}

impl RelayShared {
    fn write_stdout(&self, data: &[u8]) {
        let _guard = self.output_lock.lock().unwrap();
        let mut out = io::stdout().lock();
        let _ = out.write_all(data);
        let _ = out.flush();
    }

    fn write_bounded(&self, stream: &mut UnixStream, data: &[u8], deadline: Instant) {
        let mut written = 0;
        while written < data.len() {
            let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
                return;
            };
            if remaining.is_zero() || stream.set_write_timeout(Some(remaining)).is_err() {
                return;
            }
            match stream.write(&data[written..]) {
                Ok(0) => return,
                Ok(n) => written += n,
                Err(ref e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => return,
            }
        }
    }

    fn send_closed(&self, stream: &mut UnixStream, request_id: &str, deadline: Instant) {
        let payload = JsonValue::Object(vec![
            ("jsonrpc".to_string(), JsonValue::String("2.0".to_string())),
            ("id".to_string(), JsonValue::String(request_id.to_string())),
            (
                "error".to_string(),
                JsonValue::Object(vec![
                    ("code".to_string(), JsonValue::Number("-32000".to_string())),
                    (
                        "message".to_string(),
                        JsonValue::String("Host input closed during elicitation".to_string()),
                    ),
                ]),
            ),
        ]);
        self.write_bounded(stream, &encode_json_line(&payload), deadline);
    }

    fn route_reply(&self, response: &JsonValue) {
        let request_id = match response.get("id").and_then(|v| v.as_str()) {
            Some(id) => id,
            None => return,
        };
        let entry = {
            let mut guard = self.state.lock().unwrap();
            guard.pending.remove(request_id)
        };
        if let Some(mut entry) = entry {
            self.write_bounded(&mut entry.stream, &encode_json_line(response), entry.deadline);
        }
    }
}

struct PendingCleanupGuard {
    shared: Arc<RelayShared>,
    conn_id: u64,
}

impl Drop for PendingCleanupGuard {
    fn drop(&mut self) {
        let mut guard = self.shared.state.lock().unwrap();
        guard.pending.retain(|_, entry| entry.conn_id != self.conn_id);
    }
}

fn exchange_multiplexed(shared: Arc<RelayShared>, request: JsonValue) {
    let request_id = request.get("id").cloned().unwrap_or(JsonValue::Null);
    if let Err(err_msg) = exchange_multiplexed_inner(&shared, &request, &request_id) {
        let error_resp = JsonValue::Object(vec![
            ("jsonrpc".to_string(), JsonValue::String("2.0".to_string())),
            ("id".to_string(), request_id),
            (
                "error".to_string(),
                JsonValue::Object(vec![
                    ("code".to_string(), JsonValue::Number("-32000".to_string())),
                    (
                        "message".to_string(),
                        JsonValue::String(format!("Broker transport failed: {}", err_msg)),
                    ),
                ]),
            ),
        ]);
        shared.write_stdout(&encode_json_line(&error_resp));
    }
}

fn exchange_multiplexed_inner(
    shared: &Arc<RelayShared>,
    request: &JsonValue,
    request_id: &JsonValue,
) -> Result<(), String> {
    let mut write_stream =
        UnixStream::connect(&shared.socket_path).map_err(|e| e.to_string())?;
    let read_stream = write_stream.try_clone().map_err(|e| e.to_string())?;
    write_stream
        .write_all(&encode_json_line(request))
        .map_err(|e| e.to_string())?;

    let conn_id = shared.next_conn_id.fetch_add(1, Ordering::Relaxed);
    let _cleanup = PendingCleanupGuard {
        shared: Arc::clone(shared),
        conn_id,
    };

    let mut reader = BufReader::new(read_stream);
    loop {
        let payload = match read_line_bounded(&mut reader, MAX_FRAME_BYTES) {
            Ok(Some(line)) => line,
            Ok(None) => return Err("Broker closed before returning a response".to_string()),
            Err(e) => return Err(e.to_string()),
        };
        let response = parse_json_bytes(&payload).unwrap_or_else(|| JsonValue::Object(Vec::new()));
        if response.get("method").and_then(|v| v.as_str()) == Some("elicitation/create") {
            if let Some(elicit_id) = response.get("id").and_then(|v| v.as_str()) {
                let deadline = Instant::now() + ELICITATION_WRITE_TIMEOUT;
                let mut guard = shared.state.lock().unwrap();
                if guard.eof {
                    drop(guard);
                    shared.send_closed(&mut write_stream, elicit_id, deadline);
                    continue;
                }
                let cloned = write_stream.try_clone().map_err(|e| e.to_string())?;
                guard.pending.insert(
                    elicit_id.to_string(),
                    PendingEntry {
                        conn_id,
                        stream: cloned,
                        deadline,
                    },
                );
                drop(guard);
                shared.write_stdout(&payload);
                continue;
            }
        }
        let valid_version = response.get("jsonrpc").and_then(|v| v.as_str()) == Some("2.0");
        let has_method = response.contains_key("method");
        let has_result = response.contains_key("result");
        let has_error = response.contains_key("error");
        let id_matches = response.get("id") == Some(request_id)
            || (response.get("id") == Some(&JsonValue::Null) && has_error);
        if !valid_version || !id_matches || has_method || (has_result == has_error) {
            return Err("Broker returned an invalid response".to_string());
        }
        shared.write_stdout(&payload);
        return Ok(());
    }
}

fn run_stdio(args: CliArgs) -> Result<(), String> {
    let shared = Arc::new(RelayShared {
        socket_path: args.socket_path,
        state: Mutex::new(PendingState {
            eof: false,
            pending: HashMap::new(),
        }),
        output_lock: Mutex::new(()),
        next_conn_id: AtomicU64::new(1),
    });

    let mut capabilities: Option<JsonValue> = None;
    let mut workers: Vec<JoinHandle<()>> = Vec::new();
    let stdin = io::stdin();
    let mut reader = BufReader::new(stdin.lock());
    let mut loop_error: Option<String> = None;

    loop {
        let mut payload = Vec::new();
        match reader.read_until(b'\n', &mut payload) {
            Ok(0) => break,
            Ok(_) => {}
            Err(e) => {
                loop_error = Some(e.to_string());
                break;
            }
        }

        let request = parse_json_bytes(&payload).unwrap_or_else(|| JsonValue::Object(Vec::new()));
        let method = request.get("method").and_then(|v| v.as_str());

        if method.is_none()
            && request.contains_key("id")
            && (request.contains_key("result") || request.contains_key("error"))
        {
            shared.route_reply(&request);
            continue;
        }

        if matches!(method, Some("tools/call" | "tools/list")) && capabilities.is_some() {
            let injected = inject_broker_metadata(
                &payload,
                args.profile.as_deref(),
                &args.session_id,
            );
            let mut outbound =
                parse_json_bytes(&injected).unwrap_or_else(|| JsonValue::Object(Vec::new()));
            if let Some(params @ JsonValue::Object(_)) = outbound.get_mut("params") {
                if let Some(ref caps) = capabilities {
                    params.insert("broker_client_capabilities".to_string(), caps.clone());
                }
            }
            workers.retain(|h| !h.is_finished());
            let worker_shared = Arc::clone(&shared);
            workers.push(thread::spawn(move || {
                exchange_multiplexed(worker_shared, outbound);
            }));
            continue;
        }

        let response = match forward_payload(
            &shared.socket_path,
            args.profile.as_deref(),
            &args.session_id,
            &payload,
        ) {
            Ok(resp) => resp,
            Err(err) => {
                loop_error = Some(err);
                break;
            }
        };

        if response.is_empty() {
            if request.contains_key("id") {
                let err_resp = JsonValue::Object(vec![
                    ("jsonrpc".to_string(), JsonValue::String("2.0".to_string())),
                    (
                        "id".to_string(),
                        request.get("id").cloned().unwrap_or(JsonValue::Null),
                    ),
                    (
                        "error".to_string(),
                        JsonValue::Object(vec![
                            ("code".to_string(), JsonValue::Number("-32000".to_string())),
                            (
                                "message".to_string(),
                                JsonValue::String(
                                    "Broker closed before returning a response".to_string(),
                                ),
                            ),
                        ]),
                    ),
                ]);
                shared.write_stdout(&encode_json_line(&err_resp));
            }
            continue;
        }

        if method == Some("initialize") {
            let parsed_resp =
                parse_json_bytes(&response).unwrap_or_else(|| JsonValue::Object(Vec::new()));
            if parsed_resp.contains_key("result") {
                let elicit = request
                    .get("params")
                    .and_then(|p| p.get("capabilities"))
                    .and_then(|c| c.get("elicitation"))
                    .filter(|e| e.as_object().is_some())
                    .cloned();
                capabilities = elicit.map(|e| {
                    JsonValue::Object(vec![("elicitation".to_string(), e)])
                });
            }
        }

        if !is_jsonrpc_notification(&payload) {
            shared.write_stdout(&response);
        }
    }

    let pending: Vec<(String, PendingEntry)> = {
        let mut guard = shared.state.lock().unwrap();
        guard.eof = true;
        guard.pending.drain().collect()
    };
    for (request_id, mut entry) in pending {
        shared.send_closed(&mut entry.stream, &request_id, entry.deadline);
    }

    for handle in workers {
        let _ = handle.join();
    }

    match loop_error {
        Some(err) => Err(err),
        None => Ok(()),
    }
}

fn main() {
    let args = match parse_args() {
        Ok(Some(parsed)) => parsed,
        Ok(None) => process::exit(0),
        Err(msg) => {
            let _ = writeln!(io::stderr(), "error: {}", msg);
            process::exit(2);
        }
    };

    if let Err(err) = run_stdio(args) {
        let _ = writeln!(io::stderr(), "{}", err);
        process::exit(1);
    }
}
