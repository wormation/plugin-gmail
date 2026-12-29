use super::*;

type Render<'a> = dyn Fn(&str) -> Result<Value, String> + 'a;

pub fn content(config: &Value, render: &Render<'_>) -> Result<Value, String> {
    if config["sendMode"] == "compose" {
        return plain(config, render, "");
    }
    let value: Value = match config.get("body") {
        Some(_) => match render("body")? {
            Value::String(raw) => {
                serde_json::from_str(&raw).map_err(|_| "Body is not valid JSON")?
            }
            other => other,
        },
        None => Value::Null,
    };
    let raw = value["raw"]
        .as_str()
        .ok_or("Supply a raw base64url MIME message")?;
    let data = raw.trim_end_matches('=');
    if data.is_empty()
        || data.len() > LIMIT as usize
        || data.len() % 4 == 1
        || !data
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
        || raw.len() - data.len() > 2
        || (data.len() != raw.len() && !raw.len().is_multiple_of(4))
    {
        return Err("Supply a valid base64url MIME message within 10 MiB".into());
    }
    Ok(value)
}

fn plain(config: &Value, render: &Render<'_>, suffix: &str) -> Result<Value, String> {
    let subject = if config.get("subject").is_some() {
        text(&render("subject")?)
    } else {
        String::new()
    };
    let mut body = text(&render("text")?);
    if body.trim().is_empty() {
        return Err("Enter a non-empty message".into());
    }
    body.push_str(suffix);
    compose(&text(&render("to")?), &subject, &body)
}

fn header<'a>(headers: &'a [Value], name: &str) -> Result<Option<&'a str>, String> {
    let mut entries = headers.iter().filter(|h| {
        h["name"]
            .as_str()
            .is_some_and(|s| s.eq_ignore_ascii_case(name))
    });
    let Some(entry) = entries.next() else {
        return Ok(None);
    };
    let invalid = || format!("Cannot reply: invalid or ambiguous {name} header");
    let value = entry["value"].as_str().ok_or_else(invalid)?;
    if entries.next().is_some() || value.chars().any(char::is_control) {
        return Err(invalid());
    }
    Ok(Some(value.trim()))
}

fn address(raw: &str) -> Result<&str, String> {
    if let Some((display, rest)) = raw.split_once('<') {
        if !display.contains(['<', '>', ',', ';', '@'])
            && let Some(addr) = rest.strip_suffix('>')
        {
            return Ok(addr);
        }
        return Err("Cannot reply to multiple or ambiguous addresses".into());
    }
    // mime_message validates the resulting bare address before delivery.
    Ok(raw)
}

fn message_token(s: &str) -> bool {
    s.strip_prefix('<')
        .and_then(|v| v.strip_suffix('>'))
        .is_some_and(|id| {
            id.len() <= 960
                && id.split_once('@').is_some_and(|(local, domain)| {
                    !local.is_empty() && !domain.is_empty() && !domain.contains('@')
                })
                && id
                    .bytes()
                    .all(|b| b.is_ascii_graphic() && !matches!(b, b'<' | b'>'))
        })
}

pub fn reply(resource: &str, data: &Value, body: &str) -> Result<Value, String> {
    let has_label = |m: &Value, name: &str| {
        m["labelIds"]
            .as_array()
            .is_some_and(|ids| ids.iter().any(|id| id == name))
    };
    let parent = if resource == "threads" {
        data["messages"]
            .as_array()
            .and_then(|items| items.iter().rev().find(|m| !has_label(m, "DRAFT")))
            .filter(|m| m["threadId"] == data["id"])
            .ok_or("No matching non-draft message in this thread")?
    } else {
        data
    };
    let thread = parent["threadId"]
        .as_str()
        .filter(|s| valid_id(s))
        .ok_or("Missing Gmail thread ID")?;
    if has_label(parent, "DRAFT") {
        return Err("Cannot reply to a draft".into());
    }
    let headers = parent["payload"]["headers"]
        .as_array()
        .ok_or("Missing original message headers")?;
    let to = if has_label(parent, "SENT") {
        header(headers, "To")?
    } else {
        match header(headers, "Reply-To")? {
            Some(s) => Some(s),
            None => header(headers, "From")?,
        }
    }
    .ok_or("Missing reply address")?;
    let subject = header(headers, "Subject")?.unwrap_or_default();
    let id = header(headers, "Message-ID")?
        .filter(|s| message_token(s))
        .ok_or("Missing or invalid original Message-ID")?;
    let refs = header(headers, "References")?.unwrap_or_default();
    if refs.len() > 8192 || !refs.split_ascii_whitespace().all(message_token) {
        return Err("Cannot reply: invalid References header".into());
    }
    let mut threading = format!("In-Reply-To: {id}\r\nReferences: ");
    for reference in refs.split_ascii_whitespace().filter(|s| *s != id) {
        threading.push_str(reference);
        threading.push_str("\r\n ");
    }
    threading.push_str(id);
    threading.push_str("\r\n");
    let mut payload = mime_message(address(to)?, subject, body, &threading)?;
    payload["threadId"] = json!(thread);
    Ok(payload)
}

fn link(base: Option<&str>, run_id: &str) -> Result<String, String> {
    let missing = "Set WORMATION_PUBLIC_BASE_URL to the Admin UI origin on the server and workers";
    let origin = base.ok_or(missing)?;
    let mut url = Url::parse(origin).map_err(|_| missing)?;
    if !matches!(url.scheme(), "http" | "https")
        || url.origin().ascii_serialization() != origin
        || run_id.is_empty()
    {
        return Err(missing.into());
    }
    url.set_path("/approvals");
    url.query_pairs_mut().append_pair("run", run_id);
    Ok(format!("\n\nReview in Wormation: {url}"))
}

pub fn review(
    config: &Value,
    run_id: &str,
    inputs: &[PortItems],
    offset: u32,
    fetch: &mut impl FnMut(host::HttpRequest) -> Result<host::HttpResponse, String>,
) -> Result<NodeResult, NodeError> {
    let raw = inputs
        .iter()
        .find(|p| p.port == "main")
        .map_or("[]", |p| &p.items);
    let items: Vec<Value> =
        serde_json::from_str(raw).map_err(|_| NodeError::Config("Invalid Gmail input".into()))?;
    // One approval covers every window. The host persists the decision and resumes.
    if offset == 0 && !items.is_empty() {
        let first = Source {
            port: "main".into(),
            index: 0,
        };
        let metadata = execution_metadata(&first).map_err(NodeError::Execution)?;
        let suffix = link(metadata.admin_ui_url.as_deref(), run_id).map_err(NodeError::Config)?;
        let payload = plain(config, &|k| render(k, &first), &suffix).map_err(NodeError::Config)?;
        let request = send_request(payload).map_err(NodeError::Config)?;
        let receipt = fetch(request)
            .and_then(|r| response(r, false))
            .map_err(NodeError::Execution)?;
        if receipt["id"].as_str().is_none_or(str::is_empty) {
            return Err(NodeError::Execution(
                "Missing Gmail receipt. Check Sent Mail before retrying.".into(),
            ));
        }
    }
    Ok(NodeResult::Output(
        items
            .into_iter()
            .enumerate()
            .map(|(i, item)| {
                Outcome::Item(OutputItem {
                    port: "main".into(),
                    item: item.to_string(),
                    origin: Some(Source {
                        port: "main".into(),
                        index: offset + i as u32,
                    }),
                })
            })
            .collect(),
    ))
}

#[test]
fn unsafe_headers_and_drafts_never_become_reply_recipients() {
    let original = json!({"threadId":"thread","payload":{"headers":[
        {"name":"From","value":"person@example.org"},
        {"name":"Message-ID","value":"<a@example.org>"}
    ]}});
    for (name, value) in [
        ("From", "another@example.org"),
        ("Subject", "Line\r\nBcc: other@example.org"),
        ("Reply-To", "a@example.org, b@example.org"),
        ("Reply-To", "a@example.org <b@example.org>"),
        ("References", "<unclosed"),
        ("Message-ID", "<other@example.com>"),
    ] {
        let mut data = original.clone();
        data["payload"]["headers"]
            .as_array_mut()
            .unwrap()
            .push(json!({"name":name,"value":value}));
        assert!(reply("messages", &data, "Hi").is_err());
    }
    let mut draft = original.clone();
    draft["labelIds"] = json!(["DRAFT"]);
    assert!(reply("messages", &draft, "Hi").is_err());
    assert!(
        reply(
            "threads",
            &json!({"id":"other","messages":[original]}),
            "Hi"
        )
        .is_err()
    );
}

#[test]
fn review_needs_a_trusted_origin() {
    assert!(link(None, "abc").is_err());
    assert!(link(Some("https://example.org/path"), "abc").is_err());
    assert!(
        link(Some("https://example.org"), "a&b")
            .unwrap()
            .ends_with("/approvals?run=a%26b")
    );
}
