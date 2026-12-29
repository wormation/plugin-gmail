use super::*;

pub const KIND: &str = "gmail.messageReceived";

pub fn descriptor() -> Descriptor {
    Descriptor {
        kind: KIND.into(),
        display_name: "On message received".into(),
        category: "Triggers".into(),
        description:"Receive Inbox message IDs from a private Gmail Apps Script. Verify unsigned notifications using Get message.".into(),
        icon:"plugin:gmail".into(),
        inputs:vec![], outputs:vec!["main".into()], dynamic_outputs:false,
        automatic_retry:false, requires:vec![],
        config_schema:json!({
            "fields":[
                {"name":"applicationId","label":"Callback application ID","type":"string","required":true,"runtimeExpression":false,
                 "description":"Enter the server’s Gmail callback application ID. Keep the callback URL in Apps Script properties only."},
                {"name":"accountId","label":"Mailbox alias","type":"string","required":true,"runtimeExpression":false,
                 "description":"Use the account alias linked by the administrator and configured as ACCOUNT_ID in MessageEvents.gs. Map {{ $json.id }} into Get message."}
            ],
            "callbackTrigger":{
                "challenge":"hub-json","app":{"field":"applicationId"},"source":"/subscriptionId",
                "account":{"event":"/accountId","field":"accountId"},
                "require":[{"event":"/change","in":["received"]}],
                "example":{"subscriptionId":"inbox","accountId":"support","change":"received","id":"18abc01","threadId":"18abc00"}
            }
        }).to_string(),
    }
}

pub fn execute(ctx: Context) -> Result<NodeResult, NodeError> {
    let cfg: Value = serde_json::from_str(&ctx.config)
        .map_err(|_| NodeError::Config("Invalid Gmail callback settings".into()))?;
    if ctx.resumed
        || ["applicationId", "accountId"]
            .iter()
            .any(|k| cfg[k].as_str().is_none_or(|s| s.trim().is_empty()))
    {
        return Err(NodeError::Config(
            "Enter the callback application ID and linked mailbox alias".into(),
        ));
    }
    let raw = ctx
        .inputs
        .iter()
        .find(|p| p.port == "main")
        .map_or("[]", |p| &p.items);
    let items: Vec<Value> = serde_json::from_str(raw)
        .map_err(|_| NodeError::Execution("Invalid callback input".into()))?;
    let [item] = &items[..] else {
        return Err(NodeError::Execution(
            "Expected one Gmail notification".into(),
        ));
    };
    let event = &item["event"];
    if item["applicationId"] != cfg["applicationId"]
        || event["accountId"] != cfg["accountId"]
        || event["change"] != "received"
        || !["id", "threadId"]
            .iter()
            .all(|k| event[k].as_str().is_some_and(valid_id))
    {
        return Err(NodeError::Execution(
            "Expected a message from the configured Gmail callback".into(),
        ));
    }
    // Do not forward arbitrary fields from an unsigned sender.
    let data = json!({"verified":false, "id":event["id"], "threadId":event["threadId"],
        "applicationId":cfg["applicationId"],"accountId":cfg["accountId"]});
    Ok(NodeResult::Output(vec![Outcome::Item(OutputItem {
        port: "main".into(),
        item: data.to_string(),
        origin: None,
    })]))
}
