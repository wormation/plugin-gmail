use serde_json::{Value, json};
use url::Url;
use wormation_plugin_sdk::guest_v3::{self as api, *};

const KIND: &str = "gmail.messages";
const BASE: &str = "https://gmail.googleapis.com";
const LIMIT: u32 = 10 * 1024 * 1024;
struct Gmail;

impl api::exports::wormation::node::node::Guest for Gmail {
    fn descriptors() -> Vec<Descriptor> {
        vec![Descriptor{kind:KIND.into(),display_name:"Gmail".into(),category:"Integrations".into(),
            description:"List, retrieve or send messages in the authorized Gmail mailbox.".into(),
            icon:"brand:gmail".into(),inputs:vec!["main".into()],outputs:vec!["main".into()],
            dynamic_outputs:false,automatic_retry:true,requires:vec![Capability::Batch,Capability::Http,Capability::Expressions],
            config_schema:json!({"httpAlternative":true,"httpBodyMiB":10,"fields":[
                {"name":"operation","label":"Operation","type":"select","default":"list","options":[{"value":"list","label":"List messages"},{"value":"message","label":"Get message"},{"value":"send","label":"Send message"}],"runtimeExpression":false},
                {"name":"baseUrl","label":"API base URL","type":"string","default":BASE,"runtimeExpression":false},
                {"name":"message","label":"Message ID","type":"string","expression":true,"required":true,"showIf":{"operation":["message"]}},
                {"name":"query","label":"Query parameters","type":"keyValue","templateKeyValues":true,"expression":true},
                {"name":"body","label":"JSON payload","type":"code","expression":true,"default":"{}","showIf":{"operation":["send"]}}
            ]}).to_string()}]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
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
                .and_then(|req| host::http_fetch(&req))
                .and_then(envelope);
                match result {
                    Ok(item) => rows.push(Outcome::Item(OutputItem {
                        port: "main".into(),
                        item,
                        origin: Some(source),
                    })),
                    Err(message) => {
                        rows.push(Outcome::Failure(ItemError {
                            origin: source,
                            message,
                        }));
                        if !ctx.collect_item_errors {
                            break;
                        }
                    }
                }
            }
        }
        Ok(NodeResult::Output(rows))
    }
}
api::export_v3!(Gmail with_types_in api);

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

fn envelope(reply: host::HttpResponse) -> Result<String, String> {
    if !(200..300).contains(&reply.status) {
        // Gmail error details may echo credentials or message content.
        return Err(format!("request failed with status {}", reply.status));
    }
    let body: Value = if reply.body.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&reply.body).map_err(|_| "response is not valid JSON")?
    };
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
    Ok(json!({"status":reply.status,"headers":headers,"body":body}).to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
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
        let error = envelope(host::HttpResponse {
            status: 400,
            headers: vec![],
            body: b"sensitive".to_vec(),
        })
        .unwrap_err();
        assert_eq!(error, "request failed with status 400");
    }
}
