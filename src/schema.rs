use super::*;

// Keep the editor's dependent choices and the runtime allowlist identical.
const MAIL: &[&str] = &["messages", "threads"];
const MESSAGES: &[&str] = &["messages"];
const DRAFTS: &[&str] = &["drafts"];
const OPERATIONS: &[(&str, &str, &[&str])] = &[
    ("list", "Get many", &["messages", "drafts", "threads"]),
    ("message", "Get message", MESSAGES),
    ("draft", "Get draft", DRAFTS),
    ("thread", "Get thread", &["threads"]),
    ("addLabel", "Add label", MAIL),
    ("removeLabel", "Remove label", MAIL),
    ("markRead", "Mark as read", MESSAGES),
    ("markUnread", "Mark as unread", MESSAGES),
    ("reply", "Reply to a message", MAIL),
    ("send", "Send message", MESSAGES),
    (
        "sendAndWait",
        "Send and wait for response (with Approval)",
        MESSAGES,
    ),
    ("createDraft", "Create draft", DRAFTS),
    ("deleteDraft", "Delete draft permanently", DRAFTS),
    ("trash", "Move to Trash", MAIL),
    ("untrash", "Restore from Trash", MAIL),
];

#[derive(Clone, Copy)]
pub struct Action<'a> {
    pub resource: &'a str,
    pub op: &'a str,
}

impl Action<'_> {
    pub fn id_field(self) -> &'static str {
        match self.resource {
            "drafts" => "draftId",
            "threads" => "threadId",
            _ => "message",
        }
    }

    pub fn single(self) -> bool {
        matches!(self.op, "reply" | "deleteDraft" | "delete")
    }
}

pub fn validate<'a>(kind: &str, config: &'a Value) -> Result<Action<'a>, String> {
    if !config.is_object() {
        return Err("Expected Gmail settings".into());
    }
    if config
        .get("baseUrl")
        .is_some_and(|v| v.as_str().is_none_or(|s| s.trim_end_matches('/') != BASE))
    {
        return Err("Use https://gmail.googleapis.com for Gmail".into());
    }
    let resource = config
        .get("resource")
        .map_or(Some("messages"), Value::as_str)
        .ok_or("Select a Gmail resource")?;
    let op = if kind == DELETE {
        if !MAIL.contains(&resource) || config["confirmDelete"] != true {
            return Err("Select a message or thread and confirm permanent deletion".into());
        }
        "delete"
    } else {
        let op = config
            .get("operation")
            .map_or(Some("list"), Value::as_str)
            .ok_or("Select a Gmail operation")?;
        if !OPERATIONS
            .iter()
            .any(|(name, _, parents)| *name == op && parents.contains(&resource))
        {
            return Err("Choose an operation for the selected Gmail resource".into());
        }
        op
    };
    match op {
        "deleteDraft" if config["confirmDeleteDraft"] != true => {
            return Err("Confirm permanent draft deletion".into());
        }
        "list"
            if config
                .get("combineMessages")
                .is_some_and(|v| !v.is_boolean()) =>
        {
            return Err("combineMessages must be a boolean".into());
        }
        "send" | "createDraft"
            if config
                .get("sendMode")
                .is_some_and(|v| v != "compose" && v != "raw") =>
        {
            return Err("Select a message format".into());
        }
        _ => {}
    }
    let action = Action { resource, op };
    if !matches!(op, "list" | "send" | "sendAndWait" | "createDraft")
        && config[action.id_field()]
            .as_str()
            .is_none_or(|id| id.trim().is_empty())
    {
        return Err(format!("Enter or map {}", action.id_field()));
    }
    Ok(action)
}

fn lookup(collection: &str, fields: &str, detail: &str) -> Value {
    json!({
        "path":format!("/gmail/v1/users/me/{collection}"),
        "query":{"fields":{"value":format!("nextPageToken,{collection}({fields})")},"maxResults":{"value":"25"}},
        "search":"q","page":{"cursor":"pageToken","next":"/nextPageToken"},
        "items":format!("/{collection}"),"label":["/id"],"value":"/id","detail":detail
    })
}

fn id_field(key: &str, label: &str, help: &str, resource: &str, delete: bool) -> Value {
    let mut field = json!({"name":key,"type":"string","label":label,"required":true,"expression":true,
        "placeholder":"{{ $json.id }}","description":help,"showIf":{"resource":[resource]}});
    if !delete {
        field["hideIf"] = json!({"operation":["list","send","sendAndWait","createDraft"]});
    }
    field
}

fn schema(delete: bool) -> Value {
    let mut resources = vec![
        json!({"value":"messages","label":"Message"}),
        json!({"value":"threads","label":"Thread"}),
    ];
    if !delete {
        resources.insert(1, json!({"value":"drafts","label":"Draft"}));
    }
    let mut fields = vec![
        json!({"name":"resource","label":"Resource","type":"select","default":"messages",
        "options":resources,"runtimeExpression":false,"required":true,
        "description":if delete {"Permanently remove one message or an entire conversation. Use Gmail → Move to Trash for recoverable removal."}
            else {"Choose messages, unsent drafts or whole conversations. Permanent mail deletion uses a separate node and account."}}),
    ];
    let mut lookups = json!({
        "message":lookup("messages","id,threadId","/threadId"),
        "threadId":lookup("threads","id,snippet","/snippet")
    });
    if !delete {
        let options: Vec<_> = OPERATIONS
            .iter()
            .map(|(value, label, parents)| json!({"value":value,"label":label,"parents":parents}))
            .collect();
        fields.extend([
            json!({"name":"operation","label":"Operation","type":"select","dependsOn":"resource","required":true,
                "default":"list","searchable":true,"options":options,"runtimeExpression":false,
                "description":"Use Modify for label, read state or Trash changes. Reply needs Read and send and one input. Draft changes need Manage drafts or Modify."}),
            json!({"name":"search","label":"Search Gmail","type":"string","expression":true,"placeholder":"is:unread newer_than:7d",
                "showIf":{"operation":["list"]},"description":"Use Gmail search operators such as from: or subject:. Leave blank to list all matches."}),
            json!({"name":"labelId","label":"Label","type":"string","expression":true,"placeholder":"INBOX",
                "description":"Pick a label by name or enter its ID. Optional for lists, required for label changes. A thread change affects every message.",
                "showIf":{"resource":MAIL,"operation":["list","addLabel","removeLabel"]}}),
            json!({"name":"maxResults","label":"Results per page (1–500)","type":"string","expression":true,"placeholder":"100",
                "description":"One page per input. Gmail returns up to 100 matches by default.","showIf":{"operation":["list"]}}),
            json!({"name":"pageToken","label":"Page token","type":"string","expression":true,"showIf":{"operation":["list"]},
                "description":"Leave blank for the first page. Map {{ $json.nextPageToken }} with the same search to continue."}),
            json!({"name":"combineMessages","label":"Combine results into one item","type":"boolean","widget":"checkbox","runtimeExpression":false,
                "default":true,"initial":false,"showIf":{"operation":["list"]},"description":"Keep nextPageToken and the whole page. Otherwise each reference is a separate item with an id."}),
        ]);
        lookups["labelId"] = json!({"path":"/gmail/v1/users/me/labels","query":{"fields":{"value":"labels(id,name,type)"}},
            "items":"/labels","label":["/name"],"value":"/id","detail":"/type"});
        lookups["draftId"] = lookup("drafts", "id,message(id)", "/message/id");
        fields.push(id_field("draftId","Draft ID","Search Gmail or map the draft id, not its nested message.id. Deleting a draft is irreversible.","drafts",false));
    }
    fields.extend([
        id_field("message","Message ID","Search by Gmail query or map the message id. The second value is the thread ID.","messages",delete),
        id_field("threadId","Thread ID","Search Gmail or map threadId from a message. Reply targets the last non-draft message.","threads",delete),
    ]);
    if delete {
        fields.push(json!({"name":"confirmDelete","label":"Permanently delete this message or thread","type":"boolean","widget":"checkbox",
            "default":false,"runtimeExpression":false,"confirmationFor":"resource",
            "description":"Bypasses Trash. Verify the ID and supply exactly one input. The thread option deletes all its messages."}));
    } else {
        fields.extend([
            json!({"name":"confirmDeleteDraft","label":"Permanently delete this draft","type":"boolean","widget":"checkbox",
                "default":false,"runtimeExpression":false,"confirmationFor":"operation","showIf":{"operation":["deleteDraft"]},
                "description":"Verify the draft ID. This cannot be undone. Supply exactly one input."}),
            json!({"name":"sendMode","label":"Message format","type":"select","default":"raw","initial":"compose",
                "options":[{"value":"compose","label":"Plain text"},{"value":"raw","label":"Raw MIME (JSON)"}],"runtimeExpression":false,
                "description":"Use plain text for one recipient or supply an encoded message for advanced mail.","showIf":{"operation":["send","createDraft"]}}),
            json!({"name":"to","label":"To","type":"string","expression":true,"placeholder":"name@example.com","required":true,
                "description":"One address without a display name. For a review use the same signed-in reviewer as the following Approval node.",
                "showIf":{"operation":["send","createDraft","sendAndWait"]},"hideIf":{"operation":["send","createDraft"],"sendMode":["raw"]}}),
            json!({"name":"subject","label":"Subject","type":"string","expression":true,"description":"Optional single line of UTF-8 text.",
                "showIf":{"operation":["send","createDraft","sendAndWait"]},"hideIf":{"operation":["send","createDraft"],"sendMode":["raw"]}}),
            json!({"name":"text","label":"Message","type":"text","expression":true,"required":true,
                "description":"Plain text. Reply uses Reply-To or the sender. Send and wait emails one review link per batch: connect Approval next to pause and collect the response.",
                "showIf":{"operation":["send","createDraft","reply","sendAndWait"]},"hideIf":{"operation":["send","createDraft"],"sendMode":["raw"]}}),
            json!({"name":"body","label":"JSON payload","type":"code","expression":true,"default":"{}","required":true,
                "description":"Gmail Message JSON, for example {\"raw\":\"{{ $json.raw }}\"}. Encode the MIME message as base64url. Create draft adds the outer message field.",
                "showIf":{"operation":["send","createDraft"],"sendMode":["raw"]}}),
            json!({"name":"query","label":"Additional query parameters","type":"keyValue","templateKeyValues":true,"expression":true,
                "description":"Optional Gmail name/value pairs such as format=metadata for Get. Repeat labelIds on message and thread lists. Set each paging field only once.",
                "showIf":{"operation":["list","message","thread","draft","send"]}}),
        ]);
    }
    let mut output = Field::switch("useRawData","Raw data (full response)")
        .default_value(false).runtime_expression(false)
        .description("Include HTTP status, headers and body in one item per input, including the complete list page.").render();
    output["widget"] = json!("checkbox");
    if !delete {
        output["hideIf"] = json!({"operation":["sendAndWait"]});
    }
    fields.push(output);
    let mut schema = json!({"fields":fields,"lookups":lookups});
    if !delete {
        schema["httpAlternative"] = json!(true);
        schema["httpBodyMiB"] = json!(10);
        schema["executionMetadata"] = json!(true);
    }
    schema
}

pub fn descriptor(delete: bool) -> Descriptor {
    Descriptor {
        kind: if delete { DELETE } else { KIND }.into(),
        display_name: if delete {
            "Gmail · Permanent deletion"
        } else {
            "Gmail"
        }
        .into(),
        category: "Integrations".into(),
        description: if delete {
            "Bypass Trash and permanently delete one message or thread."
        } else {
            "Search and manage messages, conversations and drafts. Send, reply or request a review."
        }
        .into(),
        icon: "plugin:gmail".into(),
        inputs: vec!["main".into()],
        outputs: vec!["main".into()],
        dynamic_outputs: false,
        automatic_retry: false,
        requires: vec![Capability::Batch, Capability::Http, Capability::Expressions],
        config_schema: schema(delete).to_string(),
    }
}
