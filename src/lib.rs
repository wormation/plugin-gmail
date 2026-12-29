use base64::{
    Engine,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use serde_json::{Value, json};
use std::cell::Cell;
use url::Url;
use wormation_plugin_sdk::forms::Field;
use wormation_plugin_sdk::guest_v3::{self as api, *};

mod mail;
mod schema;
mod trigger;
use schema::{Action, validate};

const KIND: &str = "gmail.messages";
const DELETE: &str = "gmail.delete";
const BASE: &str = "https://gmail.googleapis.com";
const LIMIT: u32 = 10 * 1024 * 1024;
const MAX_ITEMS: usize = 100_000;
const MAX_BYTES: usize = 16 * 1024 * 1024;
struct Gmail;

// Protocol 0.3 reuses one instance for all windows of a single execution.
thread_local! {
    static BUDGET: Cell<Budget> = const { Cell::new(Budget::NEW) };
}

#[derive(Clone, Copy)]
struct Budget {
    items: usize,
    bytes: usize,
}

impl Budget {
    const NEW: Self = Self { items: 0, bytes: 2 }; // enclosing array

    fn emit(
        &mut self,
        data: Value,
        source: Source,
        rows: &mut Vec<Outcome>,
    ) -> Result<(), NodeError> {
        let count = data.as_array().map_or(1, Vec::len);
        if count > MAX_ITEMS - self.items {
            return Err(NodeError::Execution(
                "Gmail output exceeds 100,000 items".into(),
            ));
        }
        let mut push = |value: Value| {
            let item = match value {
                Value::Object(_) => value.to_string(),
                other => format!(r#"{{"value":{other}}}"#),
            };
            let size = item.len() + usize::from(self.items != 0);
            if size > MAX_BYTES - self.bytes {
                return Err(NodeError::Execution("Gmail output exceeds 16 MiB".into()));
            }
            self.items += 1;
            self.bytes += size;
            rows.push(Outcome::Item(OutputItem {
                port: "main".into(),
                item,
                origin: Some(source.clone()),
            }));
            Ok(())
        };
        match data {
            Value::Null => push(json!({})),
            Value::Array(values) => values.into_iter().try_for_each(push),
            value => push(value),
        }
    }
}

impl api::exports::wormation::node::node::Guest for Gmail {
    fn descriptors() -> Vec<Descriptor> {
        vec![
            schema::descriptor(false),
            schema::descriptor(true),
            trigger::descriptor(),
        ]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
        execute_with(&kind, ctx, render, |req| host::http_fetch(&req))
    }
}
api::export_v3!(Gmail with_types_in api);

fn execute_with(
    kind: &str,
    ctx: Context,
    render_field: impl Fn(&str, &Source) -> Result<Value, String>,
    mut fetch: impl FnMut(host::HttpRequest) -> Result<host::HttpResponse, String>,
) -> Result<NodeResult, NodeError> {
    if kind == trigger::KIND {
        return trigger::execute(ctx);
    }
    if !matches!(kind, KIND | DELETE) || ctx.resumed {
        return Err(NodeError::Config(
            "Expected a fresh Gmail invocation".into(),
        ));
    }
    let batch = ctx
        .batch
        .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
    let config: Value = serde_json::from_str(&ctx.config)
        .map_err(|_| NodeError::Config("Invalid configuration".into()))?;
    let action = validate(kind, &config).map_err(NodeError::Config)?;
    if action.single() && batch.total != 1 {
        return Err(NodeError::Config(
            "Supply exactly one item for a reply or permanent deletion".into(),
        ));
    }
    if action.op == "sendAndWait" {
        return mail::review(&config, &ctx.run_id, &ctx.inputs, batch.offset, &mut fetch);
    }
    let full = match config.get("useRawData") {
        None => false,
        Some(Value::Bool(flag)) => *flag,
        Some(_) => return Err(NodeError::Config("useRawData must be a boolean".into())),
    };
    let mut budget = if batch.offset == 0 {
        Budget::NEW
    } else {
        BUDGET.get()
    };
    let mut rows = Vec::new();
    for port in ctx.inputs.iter().filter(|p| p.port == "main") {
        let items: Vec<serde::de::IgnoredAny> = serde_json::from_str(&port.items)
            .map_err(|_| NodeError::Config("Invalid input".into()))?;
        for index in 0..items.len() {
            let source = Source {
                port: "main".into(),
                index: batch.offset + index as u32,
            };
            let result = run_item(
                action,
                &config,
                full,
                |field| render_field(field, &source),
                &mut fetch,
            );
            match result {
                Ok(data) if full => rows.push(Outcome::Item(OutputItem {
                    port: "main".into(),
                    item: data.to_string(),
                    origin: Some(source),
                })),
                Ok(data) => budget.emit(data, source, &mut rows)?,
                Err(message) => {
                    rows.push(Outcome::Failure(ItemError {
                        origin: source,
                        message,
                    }));
                    if !ctx.collect_item_errors {
                        return Ok(NodeResult::Output(rows));
                    }
                }
            }
        }
    }
    BUDGET.set(budget);
    Ok(NodeResult::Output(rows))
}

fn render(field: &str, source: &Source) -> Result<Value, String> {
    serde_json::from_str(&host::render(field, source)?).map_err(|_| format!("Invalid {field}"))
}

fn run_item(
    action: Action<'_>,
    config: &Value,
    full: bool,
    render: impl Fn(&str) -> Result<Value, String>,
    fetch: &mut impl FnMut(host::HttpRequest) -> Result<host::HttpResponse, String>,
) -> Result<Value, String> {
    let mut req = request(action, config, &render)?;
    if action.op == "reply" {
        // The batch's one extra request reads only threading metadata.
        let body = text(&render("text")?);
        if body.trim().is_empty() {
            return Err("Enter a reply".into());
        }
        let url = Url::parse(&req.url).map_err(|_| "Invalid Gmail reply target")?;
        let target = url
            .path_segments()
            .and_then(|mut path| path.next_back())
            .ok_or("Missing reply target")?;
        let metadata = response(fetch(req)?, false)?;
        if metadata["id"] != target {
            return Err("Gmail returned a different reply target. Check the ID.".into());
        }
        let payload = mail::reply(action.resource, &metadata, &body)?;
        req = send_request(payload)?;
    }
    let data = response(fetch(req)?, full)?;
    if !full && action.op == "list" && config["combineMessages"] == false {
        entries(data, action.resource)
    } else {
        Ok(data)
    }
}

fn text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn entries(mut page: Value, resource: &str) -> Result<Value, String> {
    let entries = page
        .as_object_mut()
        .ok_or("Expected a Gmail list page")?
        .remove(resource)
        .unwrap_or_else(|| json!([]));
    if !entries
        .as_array()
        .is_some_and(|items| items.iter().all(Value::is_object))
    {
        return Err(format!("Invalid Gmail {resource} list"));
    }
    Ok(entries)
}

fn compose(to: &str, subject: &str, body: &str) -> Result<Value, String> {
    mime_message(to, subject, body, "")
}

fn mime_message(to: &str, subject: &str, body: &str, threading: &str) -> Result<Value, String> {
    if to.len() > 254
        || !to.split_once('@').is_some_and(|(local, domain)| {
            !local.is_empty()
                && !domain.is_empty()
                && local
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b".!#$%&'*+-/=?^_`{|}~".contains(&c))
                && domain
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b".-".contains(&c))
        })
    {
        return Err("Enter a single email address in To".into());
    }
    if subject.chars().any(char::is_control) || subject.len() > 998 || body.trim().is_empty() {
        return Err("Use a single-line subject and a non-empty message".into());
    }
    if body.len() > LIMIT as usize / 2 {
        return Err("Plain text exceeds 5 MiB before MIME encoding".into());
    }
    // Fold UTF-8 encoded words on character boundaries (RFC 2047).
    let mut remaining = subject;
    let mut words = Vec::new();
    while !remaining.is_empty() {
        let end = remaining.floor_char_boundary(42.min(remaining.len()));
        words.push(format!(
            "=?UTF-8?B?{}?=",
            STANDARD.encode(&remaining[..end])
        ));
        remaining = &remaining[end..];
    }
    // Gmail returns some original subjects as RFC 2047 encoded words.
    let header = if !threading.is_empty() && subject.is_ascii() && subject.len() <= 989 {
        subject.to_owned()
    } else {
        words.join("\r\n ")
    };
    let mut mime = format!(
        "To: {to}\r\nSubject: {header}\r\n{threading}MIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    );
    let normalized = body.replace("\r\n", "\n").replace(['\r', '\n'], "\r\n");
    if normalized.len() > LIMIT as usize / 2 {
        return Err("Plain text exceeds 5 MiB after normalizing line endings".into());
    }
    for chunk in normalized.as_bytes().chunks(57) {
        STANDARD.encode_string(chunk, &mut mime);
        mime.push_str("\r\n");
    }
    Ok(json!({"raw":URL_SAFE_NO_PAD.encode(mime)}))
}

fn request(
    action: Action<'_>,
    config: &Value,
    render: impl Fn(&str) -> Result<Value, String>,
) -> Result<host::HttpRequest, String> {
    let Action { resource, op } = action;
    let mut url = Url::parse(&format!("{BASE}/gmail/v1/users/me/{resource}")).unwrap();
    if !matches!(op, "list" | "send" | "createDraft") {
        let value = render(action.id_field())?;
        let id = value.as_str().ok_or("Expected a Gmail ID")?.trim();
        if matches!(id, "" | "." | "..")
            || id.chars().any(char::is_control)
            || (op != "message" && !valid_id(id))
        {
            return Err("Enter a valid Gmail ID".into());
        }
        url.path_segments_mut().unwrap().push(id);
    }
    if matches!(op, "list" | "message" | "draft" | "thread" | "send") {
        query(&mut url, action, config, &render)?;
    }
    let (method, body) = match op {
        "message" | "thread" | "draft" | "list" => ("GET", None),
        "reply" => {
            url.query_pairs_mut().append_pair("format", "metadata");
            for name in [
                "From",
                "Reply-To",
                "To",
                "Subject",
                "Message-ID",
                "References",
            ] {
                url.query_pairs_mut().append_pair("metadataHeaders", name);
            }
            ("GET", None)
        }
        "send" | "createDraft" => {
            let message = mail::content(config, &render)?;
            if op == "send" {
                url.path_segments_mut().unwrap().push("send");
                ("POST", Some(message))
            } else {
                ("POST", Some(json!({"message":message})))
            }
        }
        "delete" | "deleteDraft" => ("DELETE", None),
        "trash" | "untrash" => {
            url.path_segments_mut().unwrap().push(op);
            ("POST", None)
        }
        "markRead" | "markUnread" | "addLabel" | "removeLabel" => {
            let label = if matches!(op, "markRead" | "markUnread") {
                "UNREAD".to_owned()
            } else {
                let value = render("labelId")?;
                let id = value.as_str().unwrap_or_default().trim();
                if !valid_id(id) {
                    return Err("Choose a label or enter its Gmail ID".into());
                }
                id.to_owned()
            };
            url.path_segments_mut().unwrap().push("modify");
            let field = if matches!(op, "markRead" | "removeLabel") {
                "removeLabelIds"
            } else {
                "addLabelIds"
            };
            ("POST", Some(json!({(field):[label]})))
        }
        _ => return Err("Unsupported Gmail operation".into()),
    };
    http(
        method,
        url,
        body,
        if op == "delete" {
            2 * 1024 * 1024
        } else {
            LIMIT
        },
    )
}

fn valid_id(id: &str) -> bool {
    (1..=512).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

fn query(
    url: &mut Url,
    action: Action<'_>,
    config: &Value,
    render: &impl Fn(&str) -> Result<Value, String>,
) -> Result<(), String> {
    let mut named = Vec::new();
    if action.op == "list" {
        for (field, key) in [
            ("search", "q"),
            ("labelId", "labelIds"),
            ("maxResults", "maxResults"),
            ("pageToken", "pageToken"),
        ] {
            if config.get(field).is_none() || (field == "labelId" && action.resource == "drafts") {
                continue;
            }
            let value = text(&render(field)?);
            let value = value.trim();
            if value.is_empty() {
                continue;
            }
            if key == "maxResults" && !matches!(value.parse::<u16>(), Ok(1..=500)) {
                return Err("Results per page must be between 1 and 500".into());
            }
            named.push(key.to_owned());
            url.query_pairs_mut().append_pair(key, value);
        }
    }
    if let Some(raw) = config["query"].as_array() {
        let rendered = render("query")?;
        let pairs = rendered
            .as_array()
            .filter(|a| a.len() == raw.len())
            .ok_or("Invalid query pairs")?;
        for (original, pair) in raw.iter().zip(pairs) {
            if original["name"]
                .as_str()
                .is_some_and(|s| !s.trim().is_empty())
            {
                let key = text(&pair["name"]);
                let value = text(&pair["value"]);
                if matches!(
                    key.to_ascii_lowercase().as_str(),
                    "access_token" | "oauth_token" | "method" | "_method" | "key"
                ) {
                    return Err("Use the selected Gmail credential for authentication".into());
                }
                if action.op == "list" && matches!(key.as_str(), "q" | "maxResults" | "pageToken") {
                    if named.contains(&key) {
                        return Err("Set each search option in one place only".into());
                    }
                    if key == "maxResults" && !matches!(value.parse::<u16>(), Ok(1..=500)) {
                        return Err("Results per page must be between 1 and 500".into());
                    }
                    named.push(key.clone());
                }
                url.query_pairs_mut().append_pair(&key, &value);
            }
        }
    }
    Ok(())
}

fn send_request(payload: Value) -> Result<host::HttpRequest, String> {
    http(
        "POST",
        Url::parse("https://gmail.googleapis.com/gmail/v1/users/me/messages/send").unwrap(),
        Some(payload),
        LIMIT,
    )
}

fn http(
    method: &str,
    url: Url,
    body: Option<Value>,
    limit: u32,
) -> Result<host::HttpRequest, String> {
    let mut req = host::HttpRequest {
        url: url.into(),
        method: method.into(),
        headers: vec![],
        body: None,
        timeout_ms: 30000,
        max_response_bytes: limit,
    };
    if let Some(value) = body {
        let bytes = value.to_string().into_bytes();
        if bytes.len() > limit as usize {
            return Err("Encoded Gmail request exceeds the 10 MiB limit".into());
        }
        req.body = Some(bytes);
        req.headers
            .push(("content-type".into(), "application/json".into()));
    }
    Ok(req)
}

fn response(reply: host::HttpResponse, full: bool) -> Result<Value, String> {
    match reply.status {
        401 => return Err("Gmail rejected the credential (401). Reconnect the account before retrying.".into()),
        403 => return Err("Gmail denied the request (403). Check Gmail API access and choose an account with permission for this operation.".into()),
        404 => return Err("Gmail could not find this item (404). Verify the ID and mailbox.".into()),
        429 => return Err("Gmail rate limit reached (429). Wait before reading again. Check the mailbox before repeating a write.".into()),
        500..=599 => return Err(format!("Gmail is unavailable ({}). Retry reads later. Check the mailbox before repeating a write.",reply.status)),
        _ => {}
    }
    if !(200..300).contains(&reply.status) {
        // Gmail error details may echo credentials or message content.
        return Err(format!("request failed with status {}", reply.status));
    }
    let body: Value = if reply.body.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&reply.body).map_err(|_| "response is not valid JSON")?
    };
    if !full {
        return Ok(body);
    }
    let mut headers = std::collections::BTreeMap::<String, String>::new();
    for (name, value) in reply.headers {
        headers
            .entry(name)
            .and_modify(|previous| {
                previous.push_str(", ");
                previous.push_str(&value);
            })
            .or_insert(value);
    }
    let mut item = json!({"status":reply.status,"headers":headers});
    item["body"] = body;
    Ok(item)
}

#[cfg(test)]
mod tests {
    use super::*;
    use api::exports::wormation::node::node::Guest;

    fn execute(
        kind: &str,
        ctx: Context,
        fetch: impl FnMut(host::HttpRequest) -> Result<host::HttpResponse, String>,
    ) -> Result<NodeResult, NodeError> {
        let config: Value = serde_json::from_str(&ctx.config).unwrap();
        execute_with(kind, ctx, |field, _| Ok(config[field].clone()), fetch)
    }

    fn window(config: Value, offset: u32, count: u32) -> Context {
        Context {
            run_id: "run".into(),
            node_id: "gmail".into(),
            batch: Some(BatchWindow { offset, total: 17 }),
            config: config.to_string(),
            inputs: vec![PortItems {
                port: "main".into(),
                items: json!(vec![json!({"private":1}); count as usize]).to_string(),
            }],
            resumed: false,
            collect_item_errors: false,
        }
    }

    fn reply(body: &[u8]) -> host::HttpResponse {
        host::HttpResponse {
            status: 201,
            headers: vec![("x-test".into(), "a".into()), ("x-test".into(), "b".into())],
            body: body.to_vec(),
        }
    }

    fn output(result: Result<NodeResult, NodeError>) -> Vec<Outcome> {
        let NodeResult::Output(rows) = result.unwrap() else {
            panic!("unexpected suspension")
        };
        rows
    }

    fn items(rows: Vec<Outcome>, index: u32) -> Value {
        Value::Array(
            rows.into_iter()
                .map(|row| {
                    let Outcome::Item(item) = row else {
                        panic!("expected successful item")
                    };
                    let origin = item.origin.unwrap();
                    assert_eq!(item.port, "main");
                    assert_eq!(origin.port, "main");
                    assert_eq!(origin.index, index);
                    serde_json::from_str(&item.item).unwrap()
                })
                .collect(),
        )
    }

    #[test]
    fn unsafe_or_incompatible_actions_fail_before_network() {
        for (kind, config) in [
            (
                DELETE,
                json!({"resource":"messages","message":"m","confirmDelete":"true"}),
            ),
            (
                DELETE,
                json!({"resource":"drafts","draftId":"x","confirmDelete":true}),
            ),
            (
                DELETE,
                json!({"resource":"threads","threadId":"t","confirmDelete":true}),
            ),
            (
                KIND,
                json!({"resource":"drafts","operation":"deleteDraft","draftId":"d"}),
            ),
            (
                KIND,
                json!({"operation":"reply","message":"m","text":"Hello"}),
            ),
            (
                KIND,
                json!({"resource":"threads","operation":"send","body":"{}"}),
            ),
            (
                KIND,
                json!({"operation":"delete","message":"m","confirmDelete":true}),
            ),
            (
                KIND,
                json!({"operation":"addLabel","message":"m","labelId":""}),
            ),
            (KIND, json!({"operation":"markRead","message":"m/../x"})),
            (
                KIND,
                json!({"operation":"send","body":"{\"raw\":\"not+url\"}"}),
            ),
            (
                KIND,
                json!({"query":[{"name":"access_token","value":"private"}]}),
            ),
        ] {
            let result = execute(kind, window(config, 0, 2), |_| panic!("unexpected request"));
            match result {
                Err(NodeError::Config(_)) => {}
                other => assert!(matches!(output(other).as_slice(), [Outcome::Failure(_)])),
            }
        }
    }

    #[test]
    fn reply_checks_the_selected_id_and_sends_only_once() {
        for id in ["other", "abc"] {
            let mut ctx = window(
                json!({"operation":"reply","message":"abc","text":"answer"}),
                0,
                1,
            );
            ctx.batch.as_mut().unwrap().total = 1;
            let mut calls = Vec::new();
            let result = execute(KIND, ctx, |req| {
                calls.push(req.method.clone());
                if req.method == "POST" {
                    return Err("Lost acknowledgement".into());
                }
                Ok(reply(
                    json!({"id":id,"threadId":"t","payload":{"headers":[
                        {"name":"From","value":"Person <person@example.com>"},
                        {"name":"Message-Id","value":"<first@example.com>"}
                    ]}})
                    .to_string()
                    .as_bytes(),
                ))
            });
            let rows = output(result);
            let [Outcome::Failure(error)] = rows.as_slice() else {
                panic!("expected failed reply")
            };
            assert!(error.message.contains(if id == "abc" {
                "Lost acknowledgement"
            } else {
                "different reply target"
            }));
            if id == "abc" {
                assert_eq!(calls, ["GET", "POST"])
            } else {
                assert_eq!(calls, ["GET"])
            }
        }
    }

    #[test]
    fn callback_filters_private_or_forged_fields() {
        let mut ctx = window(json!({"applicationId":"app","accountId":"support"}), 0, 1);
        let mut notification = json!({"verified":true,"applicationId":"app","event":{
            "accountId":"support","change":"received","id":"m1","threadId":"t1","body":"private"
        }});
        for key in ["id", "accountId", "change"] {
            let mut bad = notification.clone();
            bad["event"][key] = json!("invalid/path");
            ctx.inputs[0].items = json!([bad]).to_string();
            assert!(trigger::execute(ctx.clone()).is_err());
        }
        ctx.inputs[0].items = json!([notification.take()]).to_string();
        let rows = output(trigger::execute(ctx));
        let Outcome::Item(row) = &rows[0] else {
            panic!("expected event")
        };
        assert_eq!(
            serde_json::from_str::<Value>(&row.item).unwrap(),
            json!({"verified":false,"id":"m1","threadId":"t1","applicationId":"app","accountId":"support"})
        );
    }

    #[test]
    fn static_output_control_and_validation_before_dispatch() {
        let descriptors = Gmail::descriptors();
        for d in &descriptors {
            assert!(!d.automatic_retry);
            let schema = wormation_plugin_sdk::forms::schema(
                serde_json::from_str(&d.config_schema).unwrap(),
            )
            .unwrap();
            assert!(
                schema["fields"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .all(|f| f["name"] != "credential")
            );
        }
        let descriptor = &descriptors[0];
        let schema = wormation_plugin_sdk::forms::schema(
            serde_json::from_str(&descriptor.config_schema).unwrap(),
        )
        .unwrap();
        let flag = schema["fields"].as_array().unwrap().last().unwrap();
        assert_eq!(flag["name"], "useRawData");
        assert_eq!(flag["label"], "Raw data (full response)");
        assert_eq!(flag["type"], "boolean");
        assert_eq!(flag["widget"], "checkbox");
        assert_eq!(flag["default"], false);
        assert_eq!(flag["runtimeExpression"], false);
        for value in [json!("false"), json!(null), json!(1), json!([]), json!({})] {
            let ctx = window(json!({"operation":"send","useRawData":value}), 0, 1);
            assert!(matches!(
                execute(KIND, ctx, |_| panic!("sent mail")),
                Err(NodeError::Config(_))
            ));
        }
    }

    #[test]
    fn response_table_and_legacy_envelopes() {
        for (body, expected) in [
            (
                r#"{"id":7,"body":"note","headers":[],"status":"open"}"#,
                json!([{"id":7,"body":"note","headers":[],"status":"open"}]),
            ),
            (
                r#"{"items":[1,2],"next":"p"}"#,
                json!([{"items":[1,2],"next":"p"}]),
            ),
            (
                r#"{"messages":[],"nextPageToken":"a"}"#,
                json!([{"messages":[],"nextPageToken":"a"}]),
            ),
            (
                r#"[{"id":1},2,null,[3],2]"#,
                json!([{"id":1},{"value":2},{"value":null},{"value":[3]},{"value":2}]),
            ),
            ("[]", json!([])),
            ("null", json!([{}])),
            ("", json!([{}])),
            ("false", json!([{"value":false}])),
            (r#""ok""#, json!([{"value":"ok"}])),
            (r#""""#, json!([{"value":""}])),
        ] {
            for config in [
                json!({}),
                json!({"useRawData":false}),
                json!({"useRawData":true}),
            ] {
                let full = config["useRawData"] == true;
                let mut calls = 0;
                let rows = output(execute(KIND, window(config, 0, 1), |_| {
                    calls += 1;
                    Ok(reply(body.as_bytes()))
                }));
                assert_eq!(calls, 1);
                if full {
                    let parsed: Value = if body.is_empty() {
                        Value::Null
                    } else {
                        serde_json::from_str(body).unwrap()
                    };
                    assert_eq!(
                        items(rows, 0),
                        json!([{"status":201,"headers":{"x-test":"a, b"},"body":parsed}])
                    );
                } else {
                    assert_eq!(items(rows, 0), expected);
                }
            }
        }
    }

    #[test]
    fn empty_first_response_keeps_next_input_origin() {
        let mut replies = ["[]", "[1,2]"].into_iter();
        let rows = output(execute(KIND, window(json!({}), 15, 2), |_| {
            Ok(reply(replies.next().unwrap().as_bytes()))
        }));
        assert_eq!(items(rows, 16), json!([{"value":1},{"value":2}]));
        assert!(replies.next().is_none());
    }

    #[test]
    fn split_items_keep_input_order_and_global_origins() {
        let mut replies = [r#"[{"id":7},{"id":7}]"#, r#"{"id":9}"#].into_iter();
        let mut rows = output(execute(KIND, window(json!({}), 15, 2), |_| {
            Ok(reply(replies.next().unwrap().as_bytes()))
        }));
        let second = rows.split_off(2);
        assert_eq!(items(rows, 15), json!([{"id":7},{"id":7}]));
        assert_eq!(items(second, 16), json!([{"id":9}]));
        assert!(replies.next().is_none());
    }

    #[test]
    fn stop_or_collect_without_resubmitting_send() {
        for full in [false, true] {
            for collect in [false, true] {
                let mut ctx = window(
                    json!({"operation":"send","body":"{\"raw\":\"SGk\"}","useRawData":full}),
                    15,
                    2,
                );
                ctx.collect_item_errors = collect;
                let mut calls = 0;
                let rows = output(execute(KIND, ctx, |req| {
                    assert_eq!(req.method, "POST");
                    calls += 1;
                    if calls == 1 {
                        Err("lost acknowledgement".into())
                    } else {
                        Ok(reply(b"{}"))
                    }
                }));
                assert_eq!(calls, 1 + usize::from(collect));
                assert_eq!(rows.len(), calls);
                let Outcome::Failure(error) = &rows[0] else {
                    panic!("missing failure")
                };
                assert_eq!(error.origin.port, "main");
                assert_eq!(error.origin.index, 15);
                assert_eq!(error.message, "lost acknowledgement");
                if collect {
                    let Outcome::Item(item) = &rows[1] else {
                        panic!("missing receipt")
                    };
                    assert_eq!(item.origin.as_ref().unwrap().index, 16);
                }
            }
            let rows = output(execute(
                KIND,
                window(json!({"useRawData":full}), 0, 1),
                |_| Ok(reply(b"not-json")),
            ));
            assert!(
                matches!(&rows[..], [Outcome::Failure(e)] if e.message == "response is not valid JSON")
            );
        }
    }

    #[test]
    fn count_limit_spans_windows_and_resets_per_execution() {
        let mut calls = 0;
        let rows = output(execute(KIND, window(json!({}), 0, 15), |_| {
            calls += 1;
            Ok(if calls == 1 {
                reply(json!(vec![0; MAX_ITEMS - 1]).to_string().as_bytes())
            } else {
                reply(b"[]")
            })
        }));
        assert_eq!(rows.len(), MAX_ITEMS - 1);
        drop(rows);
        let mut ctx = window(json!({}), 15, 2);
        ctx.collect_item_errors = true;
        let overflow = execute(KIND, ctx, |_| {
            calls += 1;
            Ok(reply(b"[1,2]"))
        });
        assert!(matches!(overflow, Err(NodeError::Execution(e)) if e.contains("100,000")));
        assert_eq!(calls, 16);
        let reset = execute(KIND, window(json!({}), 0, 1), |_| Ok(reply(b"[1,2]")));
        assert_eq!(items(output(reset), 0), json!([{"value":1},{"value":2}]));
    }

    #[test]
    fn byte_limit_includes_wrapping_separators_and_delimiters_across_windows() {
        let overhead = json!([{"value":""}, {"value":""}]).to_string().len();
        let mut calls = 0;
        let rows = output(execute(KIND, window(json!({}), 0, 15), |_| {
            calls += 1;
            Ok(match calls {
                1 => reply(json!("a".repeat(MAX_BYTES / 2)).to_string().as_bytes()),
                2 => reply(
                    json!("a".repeat(MAX_BYTES / 2 - overhead))
                        .to_string()
                        .as_bytes(),
                ),
                _ => reply(b"[]"),
            })
        }));
        assert_eq!(rows.len(), 2);
        assert_eq!(BUDGET.get().bytes, MAX_BYTES);
        let overflow = execute(KIND, window(json!({}), 15, 1), |_| Ok(reply(b"{}")));
        assert!(matches!(overflow, Err(NodeError::Execution(e)) if e.contains("16 MiB")));
    }

    fn build(config: Value) -> Result<host::HttpRequest, String> {
        request(validate(KIND, &config)?, &config, |k| Ok(config[k].clone()))
    }
    #[test]
    fn authorization_errors_do_not_echo_mail() {
        for (status, hint) in [(401, "Reconnect"), (403, "permission")] {
            let mut denied = reply(b"private message");
            denied.status = status;
            let error = response(denied, true).unwrap_err();
            assert!(error.contains(hint) && !error.contains("private message"));
        }
    }

    #[test]
    fn named_search_and_composed_mail() {
        let req = build(json!({"search":"from:me & unread","labelId":"Label_2","maxResults":"25","pageToken":"x+="})).unwrap();
        assert!(
            req.url.ends_with(
                "?q=from%3Ame+%26+unread&labelIds=Label_2&maxResults=25&pageToken=x%2B%3D"
            )
        );
        assert!(build(json!({"maxResults":"501"})).is_err());
        assert!(
            build(json!({"search":"test","query":[{"name":"q","value":"duplicate"}]})).is_err()
        );
        let msg = compose("me@example.org", "Résumé", "Hello!").unwrap();
        let raw = String::from_utf8(
            URL_SAFE_NO_PAD
                .decode(msg["raw"].as_str().unwrap())
                .unwrap(),
        )
        .unwrap();
        assert!(
            raw.contains("Subject: =?UTF-8?B?UsOpc3Vtw6k=?=")
                && raw.ends_with("\r\n\r\nSGVsbG8h\r\n")
        );
        assert!(compose("me@example.org\nBcc: other@example.org", "hi", "ok").is_err());
        assert!(compose("me@example.org", "hi\r\nBcc: other", "ok").is_err());
    }

    #[test]
    fn split_message_page_preserves_origin_and_skips_empty() {
        let ctx = window(json!({"combineMessages":false}), 0, 1);
        let rows = output(execute(KIND, ctx, |_| {
            Ok(reply(br#"{"messages":[{"id":"a"},{"id":"b"}]}"#))
        }));
        assert_eq!(items(rows, 0), json!([{"id":"a"},{"id":"b"}]));
        assert_eq!(
            entries(json!({"resultSizeEstimate":0}), "messages").unwrap(),
            json!([])
        );
        assert!(entries(json!({"messages":[1]}), "messages").is_err());
    }

    #[test]
    fn list_preserves_repeated_labels_and_cursor() {
        let req = build(json!({"query":[{"name":"labelIds","value":"A"},{"name":"labelIds","value":"B"},{"name":"pageToken","value":"+/="}]})).unwrap();
        assert_eq!(
            req.url,
            "https://gmail.googleapis.com/gmail/v1/users/me/messages?labelIds=A&labelIds=B&pageToken=%2B%2F%3D"
        );
        assert!(req.body.is_none());
        assert_eq!(req.method, "GET");
    }
    #[test]
    fn get_uses_one_segment_in_the_current_mailbox() {
        let req = build(json!({"operation":"message","message":"a/b %?#"})).unwrap();
        assert_eq!(
            req.url,
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/a%2Fb%20%25%3F%23"
        );
        for id in ["", ".", ".."] {
            assert!(build(json!({"operation":"message","message":id})).is_err());
        }
        assert!(build(json!({"baseUrl":"https://other.invalid"})).is_err());
    }
    #[test]
    fn send_preserves_raw_and_thread() {
        let payload = json!({"raw":"_-A=","threadId":"t"});
        let req = build(json!({"operation":"send","body":payload.to_string()})).unwrap();
        assert_eq!(req.method, "POST");
        assert_eq!(
            req.url,
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
        );
        assert_eq!(req.body.unwrap(), payload.to_string().as_bytes());
        assert!(build(json!({"operation":"send","body":"{"})).is_err());
    }
    #[test]
    fn reject_without_echoing_content() {
        let error = response(
            host::HttpResponse {
                status: 400,
                headers: vec![],
                body: b"sensitive".to_vec(),
            },
            false,
        )
        .unwrap_err();
        assert_eq!(error, "request failed with status 400");
    }

    #[test]
    fn editor_explains_every_field_and_only_requests_picker_metadata() {
        for descriptor in Gmail::descriptors() {
            let schema: Value = serde_json::from_str(&descriptor.config_schema).unwrap();
            let fields = schema["fields"].as_array().unwrap();
            for field in fields {
                assert!(
                    field["description"]
                        .as_str()
                        .is_some_and(|s| !s.trim().is_empty()),
                    "{}: missing help for {}",
                    descriptor.kind,
                    field["name"]
                );
            }
            if descriptor.kind == trigger::KIND {
                assert!(schema.get("lookups").is_none());
                continue;
            }
            let lookups = schema["lookups"].as_object().unwrap();
            let permanent = descriptor.kind == DELETE;
            assert_eq!(lookups.len(), if permanent { 2 } else { 4 });
            for (name, resource, mask) in [
                ("message", "messages", "nextPageToken,messages(id,threadId)"),
                ("threadId", "threads", "nextPageToken,threads(id,snippet)"),
                ("draftId", "drafts", "nextPageToken,drafts(id,message(id))"),
                ("labelId", "labels", "labels(id,name,type)"),
            ] {
                if permanent && matches!(name, "draftId" | "labelId") {
                    continue;
                }
                let route = &lookups[name];
                assert_eq!(route["path"], format!("/gmail/v1/users/me/{resource}"));
                assert_eq!(route["query"]["fields"]["value"], mask);
                assert_eq!(route["value"], "/id");
                assert!(
                    fields
                        .iter()
                        .any(|f| f["name"] == name && f["expression"] == true)
                );
            }
        }
    }
}
