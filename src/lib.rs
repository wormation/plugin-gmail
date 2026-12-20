use serde_json::{Value, json};
use std::cell::Cell;
use url::Url;
use wormation_plugin_sdk::forms::Field;
use wormation_plugin_sdk::guest_v3::{self as api, *};

const KIND: &str = "gmail.messages";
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
        let mut output = Field::switch("useRawData", "Raw data (full response)")
            .default_value(false)
            .runtime_expression(false)
            .description("Include status, headers and body in one item per request.")
            .render();
        output["widget"] = json!("checkbox");
        vec![Descriptor{kind:KIND.into(),display_name:"Gmail".into(),category:"Integrations".into(),
            description:"List, retrieve or send messages in the authorized Gmail mailbox.".into(),
            icon:"brand:gmail".into(),inputs:vec!["main".into()],outputs:vec!["main".into()],
            dynamic_outputs:false,automatic_retry:true,requires:vec![Capability::Batch,Capability::Http,Capability::Expressions],
            config_schema:json!({"httpAlternative":true,"httpBodyMiB":10,"fields":[
                {"name":"operation","label":"Operation","type":"select","default":"list","options":[{"value":"list","label":"List messages"},{"value":"message","label":"Get message"},{"value":"send","label":"Send message"}],"runtimeExpression":false},
                {"name":"baseUrl","label":"API base URL","type":"string","default":BASE,"runtimeExpression":false},
                {"name":"message","label":"Message ID","type":"string","expression":true,"required":true,"showIf":{"operation":["message"]}},
                {"name":"query","label":"Query parameters","type":"keyValue","templateKeyValues":true,"expression":true},
                {"name":"body","label":"JSON payload","type":"code","expression":true,"default":"{}","showIf":{"operation":["send"]}},
                output
            ]}).to_string()}]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
        execute(&kind, ctx, |req| host::http_fetch(&req))
    }
}
api::export_v3!(Gmail with_types_in api);

fn execute(
    kind: &str,
    ctx: Context,
    mut fetch: impl FnMut(host::HttpRequest) -> Result<host::HttpResponse, String>,
) -> Result<NodeResult, NodeError> {
    if kind != KIND || ctx.resumed {
        return Err(NodeError::Config(
            "Expected a fresh Gmail invocation".into(),
        ));
    }
    let batch = ctx
        .batch
        .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
    let config: Value = serde_json::from_str(&ctx.config)
        .map_err(|_| NodeError::Config("Invalid configuration".into()))?;
    let operation = validate(&config).map_err(NodeError::Config)?;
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
            let result = request(operation, &config, |field| {
                serde_json::from_str(&host::render(field, &source)?)
                    .map_err(|_| format!("Invalid {field}"))
            })
            .and_then(&mut fetch)
            .and_then(|reply| response(reply, full));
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

fn validate(config: &Value) -> Result<&'static str, String> {
    if config["baseUrl"]
        .as_str()
        .unwrap_or(BASE)
        .trim_end_matches('/')
        != BASE
    {
        return Err("Use https://gmail.googleapis.com for Gmail".into());
    }
    match config["operation"].as_str().unwrap_or("list") {
        "message" if config["message"].as_str().is_none_or(str::is_empty) => {
            Err("fill in `message`".into())
        }
        "message" => Ok("message"),
        "list" => Ok("list"),
        "send" => Ok("send"),
        _ => Err("select a supported operation".into()),
    }
}

fn text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn request(
    operation: &str,
    config: &Value,
    render: impl Fn(&str) -> Result<Value, String>,
) -> Result<host::HttpRequest, String> {
    let mut url = Url::parse("https://gmail.googleapis.com/gmail/v1/users/me/messages").unwrap();
    let method = match operation {
        "message" => {
            let id = text(&render("message")?);
            if matches!(id.as_str(), "" | "." | "..") {
                return Err("API path segments cannot be empty or dot segments".into());
            }
            url.path_segments_mut().unwrap().push(&id);
            "GET"
        }
        "send" => {
            url.path_segments_mut().unwrap().push("send");
            "POST"
        }
        _ => "GET",
    };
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
                url.query_pairs_mut()
                    .append_pair(&text(&pair["name"]), &text(&pair["value"]));
            }
        }
    }
    let mut req = host::HttpRequest {
        url: url.into(),
        method: method.into(),
        headers: vec![],
        body: None,
        timeout_ms: 30000,
        max_response_bytes: LIMIT,
    };
    if method == "POST" {
        let raw = if config["body"].is_string() {
            text(&render("body")?)
        } else {
            "{}".into()
        };
        let value: Value = if raw.trim().is_empty() {
            Value::Null
        } else {
            serde_json::from_str(&raw).map_err(|_| "body is not valid JSON")?
        };
        req.body = Some(value.to_string().into_bytes());
        req.headers
            .push(("content-type".into(), "application/json".into()));
    }
    Ok(req)
}

fn response(reply: host::HttpResponse, full: bool) -> Result<Value, String> {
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
    fn static_output_control_and_validation_before_dispatch() {
        let descriptor = Gmail::descriptors().pop().unwrap();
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
                let mut ctx = window(json!({"operation":"send","useRawData":full}), 15, 2);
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
        request(validate(&config)?, &config, |k| Ok(config[k].clone()))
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
}
