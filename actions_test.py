"""Install the exact candidate into a disposable tenant with loopback-only Gmail."""
import argparse
import base64
from copy import deepcopy
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from unittest.mock import patch
import urllib.request
from urllib.parse import parse_qs, urlsplit
import uuid

from parity import AUTH, HOSTS, ORIGIN, SCOPE, TOKEN

sys.path.insert(0, str(Path("../../wormation/crates/plugin-host/fixtures").resolve()))
import consent
import cutover
import integration as api

ROOT = "/gmail/v1/users/me/"
SCOPES = {"read": "readonly", "send": "send", "both": "readonly send", "modify": "modify",
          "drafts": "drafts", "delete": "messages.delete", "pick": "messages.delete messages.readonly"}
PICKERS = {"message": "messages", "threadId": "threads", "draftId": "drafts"}
ROWS = {"messages": dict(id="m1", threadId="t1"), "threads": dict(id="t1", snippet="Invoice"),
        "drafts": dict(id="r-draft", message=dict(id="m2"))}
HEADERS = [{"name": name, "value": value} for name, value in (
    ("From", "Person <sender@example.test>"), ("Reply-To", "reply@example.test"),
    ("To", "customer@example.test"), ("Subject", "Invoice"),
    ("Message-Id", "<parent@example.test>"), ("References", "<root@example.test>"))]
MESSAGE = dict(ROWS["messages"], payload=dict(headers=HEADERS))
THREAD = dict(id="t1", messages=[MESSAGE, dict(MESSAGE, id="m2", labelIds=["SENT"]),
                                 dict(id="m3", labelIds=["DRAFT"])])
GET = {"messages": MESSAGE, "threads": THREAD, "drafts": ROWS["drafts"]}
OUTCOMES = ("approved", "rejected", "timeout")


class Mailbox:
    def __init__(self):
        self.oauth = consent.OAuth(TOKEN)
        self.calls = []
        self.lose_write = False

    def __call__(self, method, path, headers, raw):
        if path == "/token":
            return self.oauth.exchange(method, path, headers, raw)
        assert headers["x-fixture-origin"] == ORIGIN and path.startswith(ROOT)
        parsed = urlsplit(path)
        route = parsed.path.removeprefix(ROOT)
        resource = route.split("/")[0]
        query = parse_qs(parsed.query)
        access = headers["Authorization"].removeprefix("Bearer access-")
        assert access in SCOPES
        self.calls.append((method, route, query, json.loads(raw) if raw else None, access))
        if method != "GET" and self.lose_write:
            return None, None
        if method == "DELETE":
            return 204, b""
        if method == "POST":
            return 200, dict(id="sent" if route == "messages/send" else ROWS[resource]["id"])
        if route == "labels":
            return 200, dict(labels=[dict(id="Label_7", name="Receipts", type="user"),
                                     dict(id="INBOX", name="Inbox", type="system")])
        if route == resource:
            if query.get("q") == ["none"]:
                return 200, {}
            second = query.get("pageToken") == ["page+/="]
            row = ROWS[resource]
            page = {resource: [dict(row, id="second") if second else row]}
            if not second:
                page["nextPageToken"] = "page+/="
            return 200, page
        return 200, GET[resource]


def reject_invalid_manifests(call, bundle, work):
    """Make sure both host entry points enforce the same picker contract."""
    data = json.loads(bundle.read_bytes())
    component = work / "plugin.wasm"
    component.write_bytes(base64.b64decode(data["component"], validate=True))
    path = work / "invalid.json"
    output = work / "invalid.wormation-plugin"
    invalid = "invalid OAuth lookup"
    missing = "must match a declared path"
    for account, change, reason in [
        ("gmail", {"path": ROOT + "labels"}, invalid),  # duplicate primary path
        ("gmail", {"path": ROOT + "messages/{id}"}, invalid),
        ("gmail", {"path": ROOT + "messages?q=x"}, invalid),
        ("gmail", {"access": ["unknown"]}, invalid),
        ("gmail", {"access": []}, invalid),
        ("gmail", {"path": ROOT + "messages/other"}, missing),
        ("deletion", {"path": ROOT + "drafts"}, missing),
    ]:
        manifest = deepcopy(data["manifest"])
        manifest.pop("signature", None)
        credential, = [c for c in manifest["credential_types"] if c["id"] == account]
        credential["auth"]["lookup"]["additional"][0].update(change)
        path.write_text(json.dumps(manifest))
        pack = subprocess.run([api.SERVER, "plugin", "pack", "--manifest", path, "--component", component,
                               "--output", output], capture_output=True, text=True)
        assert pack.returncode and reason in pack.stderr and not output.exists(), (change, pack.stderr)
        try:
            call("PluginService/UploadPlugin", manifestJson=path.read_text(), component=data["component"])
        except RuntimeError as err:
            assert reason in str(err), (change, err)
        else:
            raise AssertionError(f"Upload accepted {account} picker change: {change}")
    assert not call("PluginService/ListPlugins").get("plugins")
    print("Packer and upload rejected malformed and mismatched OAuth picker paths and access", flush=True)


def install(call, bundle, mock):
    plugin = api.install(call, bundle)
    kinds = {k.split("@")[0].split(".")[-1]: k for k in plugin["kinds"]}
    assert set(kinds) == {"messages", "delete", "messageReceived"}
    normal, = [r for r in plugin["credentialRequests"] if r["label"] == "Gmail"]
    deletion, = [r for r in plugin["credentialRequests"] if r["label"] == "Gmail · Permanent deletion"]
    for path in ["labels", *PICKERS.values()]:
        assert "GET " + ROOT + path in normal["strategy"]
    activation = dict(package="gmail", version=plugin["version"], installation=plugin["installation"],
                      enabled=True, hosts=HOSTS, approvedTypes=[normal["id"], deletion["id"]],
                      acknowledgeUnsigned=True)
    activate = "PluginService/SetPluginActivation"
    # Simulate a live previous-generation worker during capability review.
    cap = "host:plugin-oauth-permissions-v5"
    epoch = "SET wormation.behavior_epoch='1'; SET wormation.plugin_protocol='0.3.0'; "
    def downgrade():
        call.sql(epoch + f"""INSERT INTO worker_registrations
            (instance_id,worker_id,version,build_commit,last_seen_at,credential_key_id,
             queue_backend,execution_store,pause_supported,outstanding_claims,node_capabilities)
            SELECT gen_random_uuid(),'fixture-older','0.78.0',build_commit,now(),credential_key_id,
                   queue_backend,execution_store,pause_supported,0,array_remove(node_capabilities,'{cap}')
            FROM worker_registrations WHERE NOT stopped LIMIT 1""")
    def restore():
        call.sql(epoch + "DELETE FROM worker_registrations WHERE worker_id='fixture-older'")
    downgrade()
    try:
        call(activate, **activation)
    except RuntimeError as err:
        assert "upgrade all live workers" in str(err), err
    else:
        raise AssertionError("An older worker accepted multiple paths")
    finally:
        restore()
    call(activate, **activation)
    accounts = {}
    for access, scopes in SCOPES.items():
        recipe = deletion if access in ("delete", "pick") else normal
        account = call("CredentialService/CreateCredential", name="Gmail " + access, type=recipe["id"],
                       fields=dict(client_id="fixture", client_secret="sentinel", access=access))["credential"]["id"]
        mock.oauth.authorize(call, account, access, AUTH, " ".join(SCOPE + s for s in scopes.split()))
        accounts[access] = account
    flow = call("FlowService/CreateFlow", name="Find Gmail IDs")["flow"]["id"]
    request = dict(kind=kinds["messages"], flowId=flow, credentialId=accounts["read"], field="message")
    def denied():
        try:
            call("PluginService/LookupPluginChoices", **request)
        except RuntimeError:
            assert not mock.calls
        else:
            raise AssertionError("Picker available without worker support or grant")
    denied()
    operations = [dict(kind=kinds[key], operation="choices:" + field, approved=True)
                  for key, fields in [("messages", [*PICKERS, "labelId"]), ("delete", ["message", "threadId"])]
                  for field in fields]
    operations.append(dict(kind=kinds["messageReceived"], operation="callback-trigger", approved=True))
    activation["operations"] = operations
    call(activate, **activation)
    downgrade()
    try:
        denied()
    finally:
        restore()
    return kinds, accounts, normal["id"], deletion["id"], flow, activation


def pickers(call, mock, kinds, accounts, flow):
    for field, collection in PICKERS.items():
        for node in (["messages"] if field == "draftId" else ["messages", "delete"]):
            def lookup(access, **options):
                return call("PluginService/LookupPluginChoices", kind=kinds[node], flowId=flow,
                            field=field, credentialId=accounts[access], **options)
            for access in (["delete"] if node == "delete" else
                           ["send"] if field == "draftId" else ["send", "drafts"]):
                mock.calls.clear()
                try:
                    lookup(access)
                except RuntimeError as err:
                    assert "read access" in str(err) and not mock.calls, err
                else:
                    raise AssertionError((node, field, access))
            access = "pick" if node == "delete" else ("drafts" if field == "draftId" else "read")
            search = "subject:invoice & café"
            mock.calls.clear()
            page = lookup(access, search=search)
            assert page["choices"][0]["value"] == ROWS[collection]["id"]
            assert "page+/=" not in json.dumps(page)
            next_page = lookup(access, search=search, continuation=page["continuation"])
            assert next_page["choices"][0]["value"] == "second" and "continuation" not in next_page
            assert len(mock.calls) == 2
            for index, (method, path, query, body, who) in enumerate(mock.calls):
                assert (method, path, body, who) == ("GET", collection, None, access)
                assert query["q"] == [search] and query["maxResults"] == ["25"]
                assert query.get("pageToken") == (["page+/="] if index else None)
            assert not lookup(access, search="none").get("choices")
    print("Picker grants, worker compatibility, access, empty pages and private cursors passed", flush=True)


def picker_isolation(call, mock, kinds, accounts, flow, activation):
    base = dict(kind=kinds["messages"], flowId=flow, field="message", credentialId=accounts["read"],
                search="subject:invoice")
    lookup = "PluginService/LookupPluginChoices"
    activate = "PluginService/SetPluginActivation"

    def denied(**changes):
        mock.calls.clear()
        try:
            call(lookup, **(base | changes))
        except RuntimeError as err:
            assert "lookup approval" in str(err) and not mock.calls, err
        else:
            raise AssertionError("Lookup outside the reviewed field or continuation was allowed")

    token = call(lookup, **base)["continuation"]
    other_flow = call("FlowService/CreateFlow", name="Another Gmail search")["flow"]["id"]
    for changed in [dict(field="threadId"), dict(search="from:someone"),
                    dict(credentialId=accounts["both"]), dict(flowId=other_flow),
                    dict(kind=kinds["delete"], credentialId=accounts["pick"])]:
        denied(continuation=token, **changed)

    # Each node's message picker has an independent grant, even though the path is shared.
    remaining = [op for op in activation["operations"]
                 if (op["kind"], op["operation"]) != (base["kind"], "choices:message")]
    call(activate, **dict(activation, operations=remaining))
    denied()
    denied(continuation=token)
    thread = call(lookup, **dict(base, field="threadId"))
    assert thread["choices"][0]["value"] == "t1"
    deletion = call(lookup, **dict(base, kind=kinds["delete"], credentialId=accounts["pick"]))
    assert deletion["choices"][0]["value"] == "m1"
    result = api.run(call, base["kind"], dict(operation="message", credential=accounts["read"],
                                             message="{{ $json.id }}"), [dict(id="m1")])
    assert result["status"] == "succeeded" and json.loads(result["itemsJson"]) == [MESSAGE]
    assert [(method, path, access) for method, path, _, _, access in mock.calls] == [
        ("GET", "threads", "read"), ("GET", "messages", "pick"), ("GET", "messages/m1", "read")]
    call(activate, **activation)
    assert call(lookup, **base)["choices"][0]["value"] == "m1"
    print("Picker revocation, mapped IDs, independent approvals and cursor isolation passed", flush=True)


def decode(payload):
    raw = base64.urlsafe_b64decode(payload["raw"] + "===")
    return BytesParser(policy=policy.default).parsebytes(raw)


def actions(call, mock, kinds, accounts):
    def run(access, config, *, inputs=None, count=1, ok=True, node="messages"):
        mock.calls.clear()
        data = api.run(call, kinds[node], dict(config, credential=accounts[access]), inputs or [{}])
        assert len(mock.calls) == count and (data["status"] == "succeeded") == ok, (
            access, config, len(mock.calls), data.get("error"))
        assert all(c[-1] == access for c in mock.calls)
        return json.loads(data.get("itemsJson") or "[]")
    for field, resource in PICKERS.items():
        row = ROWS[resource]
        path = resource + "/" + row["id"]
        config = {"resource": resource, field: row["id"]}
        list_page = dict(resource=resource, operation="list", combineMessages=True, maxResults="1")
        first, = run("read", list_page)
        assert first[resource] == [row]
        second, = run("read", dict(list_page, pageToken=first["nextPageToken"], combineMessages=False))
        assert second == dict(row, id="second")
        assert run("read", dict(config, operation=resource[:-1])) == [GET[resource]]
        assert mock.calls[0][:2] == ("GET", path)
        if resource == "drafts":
            create = dict(resource=resource, operation="createDraft", sendMode="compose",
                          to="user@example.test", subject="Draft", text="Hello")
            run("read", create, ok=False, count=0)
            run("drafts", create)
            assert mock.calls[0][:2] == ("POST", "drafts")
            assert decode(mock.calls[0][3]["message"])["Subject"] == "Draft"
            run("drafts", dict(config, operation="deleteDraft"), ok=False, count=0)
            assert run("drafts", dict(config, operation="deleteDraft", confirmDeleteDraft=True)) == [{}]
            assert mock.calls[0][:2] == ("DELETE", path)
            continue
        for op in ["addLabel", "removeLabel"] + (["markRead", "markUnread"] if field == "message" else []):
            change = dict(config, operation=op, labelId="Label_7")
            run("read", change, ok=False, count=0)
            run("modify", change)
            key = "addLabelIds" if op in ("addLabel", "markUnread") else "removeLabelIds"
            assert mock.calls[0][:4] == ("POST", path + "/modify", {}, {key: [
                "UNREAD" if op.startswith("mark") else "Label_7"]})
        for op in ["trash", "untrash"]:
            run("modify", dict(config, operation=op))
            assert mock.calls[0][:2] == ("POST", path + "/" + op)
        reply = dict(config, operation="reply", text="Response")
        run("both", reply, inputs=[{}, {}], count=0, ok=False)
        run("both", reply, count=2)
        preflight, send = mock.calls
        assert preflight[:2] == ("GET", path) and preflight[2]["format"] == ["metadata"]
        assert send[:2] == ("POST", "messages/send") and send[3]["threadId"] == "t1"
        mail = decode(send[3])
        assert mail["To"] == ("reply@example.test" if field == "message" else "customer@example.test")
        assert mail["Subject"] == "Invoice" and mail["In-Reply-To"] == "<parent@example.test>"
        assert mail["References"].split() == ["<root@example.test>", "<parent@example.test>"]
        assert mail.get_content() == "Response"
        run("delete", config, node="delete", count=0, ok=False)
        remove = dict(config, confirmDelete=True)
        run("delete", remove, node="delete", inputs=[{}, {}], count=0, ok=False)
        assert run("delete", remove, node="delete") == [{}]
        assert mock.calls[0][:2] == ("DELETE", path)
        mock.lose_write = True
        run("pick", remove, node="delete", ok=False)
        run("modify", reply, count=2, ok=False)
        mock.lose_write = False
    print("Draft, message and thread operations, threaded MIME and single-attempt failures passed", flush=True)


def examples(call, kinds, normal, deletion, export):
    def node(key, kind, **config):
        return dict(id=key, type=kind, config=config)
    def flow(key, nodes, account):
        for i, n in enumerate(nodes):
            n["position"] = dict(x=270*i, y=0)
        edges = [{"from":a["id"], "to":b["id"]} for a, b in zip(nodes, nodes[1:])]
        if key == "Review request":
            for i, outcome in enumerate(OUTCOMES):
                nodes.append(dict(node(outcome, "core.noop"), position=dict(x=810, y=160*(i-1))))
                edges.append({"from": "review", "to": outcome, "from_port": outcome})
        return dict(key=str(uuid.uuid5(uuid.NAMESPACE_URL, "wormation/gmail/"+key)), name="Gmail · "+key,
                    settings=dict(tags=["node-smoke-test"]), credentials=[dict(
                        name="Gmail "+account, type=deletion if account == "delete" else normal)],
                    definition=dict(nodes=nodes, edges=edges))
    credential = "rustmation:credential:0"
    start = node("start", "trigger.start")
    bundle = dict(format=1, variables={}, flows=[
        flow("Inbox", [
            node("watch", kinds["messageReceived"], applicationId="mail", accountId="support"),
            node("get", kinds["messages"], credential=credential, operation="message", message="{{ $json.id }}"),
        ], "read"),
        flow("Review request", [
            start, node("send", kinds["messages"], credential=credential, operation="sendAndWait",
                        to=cutover.EMAIL, subject="Invoice review", text="Please review this invoice."),
            node("review", "core.approval", approverEmail=cutover.EMAIL, timeoutSeconds=3600,
                 prompt="Approve the invoice?"),
        ], "send"),
        flow("Deletion safety check", [
            start, node("delete", kinds["delete"], credential=credential, resource="messages",
                        message="fixture-only", confirmDelete=False),
        ], "delete"),
    ])
    payload = json.dumps(bundle, indent=2, ensure_ascii=False)
    ids = call("VersionService/ImportBundle", bundleJson=payload)["flowIds"]
    path = Path("smoke-actions.json")
    if export:
        path.write_text(payload + "\n")
    else:
        assert json.loads(path.read_bytes()) == bundle
    flows = [call("FlowService/GetFlow", id=i)["flow"] for i in ids]
    return {f["name"].split(" · ")[1]: f for f in flows}


def callback(call, mock, flow, work, options, app):
    env = dict(PATH=os.environ["PATH"], HOME=work, DATABASE_URL=call.database, **options)
    def account(action):
        cutover.cmd(api.SERVER, "callback-account", "--package", "gmail", "--app", "mail",
                    "--account", "support", action, env=env, cwd=work)
    account("link")
    # Keep production mail retention at the tenant default in the sample.
    # Only the disposable mailbox needs to record full responses for inspection.
    flow["settings"]["dataPolicy"] = "DATA_POLICY_FULL"
    flow = call("FlowService/SaveFlow", flow=flow, expectedDraftVersion=flow["draftVersion"])["flow"]
    flow = call("VersionService/PublishFlow", flowId=flow["id"],
                expectedDraftVersion=flow["draftVersion"])["flow"]
    call("VersionService/SetFlowActive", flowId=flow["id"], enabled=True,
         expectedPublishedVersion=flow["publishedVersion"])
    url = f'{call.url}/callbacks/gmail/mail/{app["callbackToken"]}'
    mock.calls.clear()
    def deliver(**update):
        event = dict(subscriptionId="inbox", accountId="support", change="received",
                     id="m1", threadId="t1", eventId="m1") | update
        req = urllib.request.Request(url, json.dumps(event).encode(), {"Content-Type":"application/json"})
        with urllib.request.urlopen(req, timeout=5) as reply:
            assert reply.status == 200
    deliver(accountId="other")
    deliver(subscriptionId="other")
    deliver(change="other")
    deliver()
    deliver()
    run, = call("RunService/ListRuns", flowId=flow["id"], limit=10)["runs"]
    call("RunService/WatchRun", runId=run["id"])
    def result(node):
        out = call("RunService/GetNodeData", runId=run["id"], nodeId=node, side="DATA_SIDE_OUTPUT",
                   sourceNodeId=node, sourcePort="main")
        assert out["status"] == "succeeded", out.get("error")
        return json.loads(out["itemsJson"])
    output = result("watch")
    assert output == [dict(verified=False, applicationId="mail", accountId="support",
                           id="m1", threadId="t1")], output
    assert result("get") == [MESSAGE] and mock.calls == [("GET", "messages/m1", {}, None, "read")]
    account("unlink")
    deliver(id="m2", eventId="m2")
    remaining, = call("RunService/ListRuns", flowId=flow["id"], limit=10)["runs"]
    assert remaining["id"] == run["id"] and len(mock.calls) == 1
    print("Imported Inbox example: routing, deduplication, authenticated Get and unlink passed", flush=True)


def review(call, mock, flow, outcome, *, decide_in_browser=None):
    mock.calls.clear()
    if outcome == "timeout":
        flow = deepcopy(flow)
        gate, = [node for node in flow["nodes"] if node["id"] == "review"]
        gate["configJson"] = json.dumps(dict(json.loads(gate["configJson"]), timeoutSeconds=1))
    items = [dict(index=i) for i in range(17)]
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson=json.dumps(items))["runId"]
    def pending():
        requests = call("RunService/ListApprovals", runId=run).get("approvals")
        if not requests:
            state = call("RunService/GetRun", runId=run)["state"]["run"]
            assert state["status"] != "failed", state.get("error")
        return requests
    cutover.ready(pending)
    request, = pending()
    send, = mock.calls
    assert send[:2] == ("POST", "messages/send") and send[-1] == "send"
    mail = decode(send[3])
    link = mail.get_content().split()[-1]
    assert mail["To"] == cutover.EMAIL and link == call.url+"/approvals?run="+run
    raw = call("RunService/GetNodeData", runId=run, nodeId="send", side="DATA_SIDE_OUTPUT")
    assert json.loads(raw["itemsJson"]) == items
    if decide_in_browser:
        decide_in_browser(link)
    elif outcome != "timeout":
        decision = "APPROVAL_DECISION_APPROVE" if outcome == "approved" else "APPROVAL_DECISION_REJECT"
        call("RunService/DecideApproval", approvalId=request["id"], decision=decision)
    call("RunService/WatchRun", runId=run)
    assert call("RunService/GetRun", runId=run)["state"]["run"]["status"] == "succeeded"
    decision, = call("RunService/ListApprovals", runId=run)["approvals"]
    assert decision["status"] == "APPROVAL_STATUS_" + outcome.upper()
    for port in OUTCOMES:
        branch = call("RunService/GetNodeData", runId=run, nodeId=port, side="DATA_SIDE_OUTPUT")
        assert branch["status"] == ("succeeded" if port == outcome else "skipped"), (port, branch["status"])
        if port == outcome:
            assert json.loads(branch["itemsJson"]) == items
    assert len(mock.calls) == 1
    print("Imported review example: 17 items, one trusted link, wait,", outcome, "and resume passed", flush=True)


def lost_review(call, mock, flow):
    mock.calls.clear()
    mock.lose_write = True
    try:
        run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson="[{}]")["runId"]
        call("RunService/WatchRun", runId=run)
        assert call("RunService/GetRun", runId=run)["state"]["run"]["status"] == "failed"
        assert not call("RunService/ListApprovals", runId=run).get("approvals")
        send, = mock.calls
        assert send[:2] == ("POST", "messages/send")
    finally:
        mock.lose_write = False
    print("Lost review acknowledgement stopped before Approval after one attempt")


def safety_check(call, mock, flow):
    mock.calls.clear()
    run = call("RunService/StartRun", flowId=flow["id"], draft=flow, inputJson="[{}]")["runId"]
    call("RunService/WatchRun", runId=run)
    state = call("RunService/GetRun", runId=run)["state"]["run"]
    assert state["status"] == "failed" and "confirm permanent deletion" in state["error"], state
    assert not mock.calls
    print("Imported deletion example refused unconfirmed removal without an API call")


def deletion_access(call, mock, kinds, accounts, activation, normal):
    """A confirmation cannot substitute for the separately approved deletion account."""
    mock.calls.clear()
    remove = dict(resource="messages", message="fixture-only", confirmDelete=True)
    for kind, config in [
        ("delete", dict(remove, credential=accounts["modify"])),
        ("messages", dict(operation="message", message="fixture-only", credential=accounts["pick"])),
    ]:
        try:
            result = api.run(call, kinds[kind], config, [{}])
        except RuntimeError as err:
            assert "credential" in str(err).lower(), err
        else:
            assert result["status"] == "failed", result
        assert not mock.calls

    def revoke():
        keep = [op for op in activation["operations"] if op["kind"] != kinds["delete"]]
        call("PluginService/SetPluginActivation", **dict(activation, approvedTypes=[normal], operations=keep))

    result = api.resume_snapshot(call, kinds["delete"], dict(remove, credential=accounts["delete"]),
                                 [{}], before_resume=revoke)
    assert result["status"] == "failed" and not mock.calls
    result = api.run(call, kinds["messages"], dict(operation="message", message="m1",
                                                   credential=accounts["read"]), [{}])
    assert result["status"] == "succeeded" and mock.calls == [("GET", "messages/m1", {}, None, "read")]
    call("PluginService/SetPluginActivation", **activation)
    print("Ordinary and deletion credentials stayed separate; revocation stopped a paused deletion")


def missing_review_origin(bundle):
    """OAuth still has its server redirect URI; only the worker is missing the UI origin."""
    start = cutover.process

    def process(binary, env, cwd, **options):
        if binary == api.WORKER:
            env = env.copy()
            del env["WORMATION_PUBLIC_BASE_URL"]
        return start(binary, env, cwd, **options)

    mock = Mailbox()
    with patch.object(cutover, "process", process), api.tenant(mock) as call:
        plugin = api.install(call, bundle)
        normal, = [r["id"] for r in plugin["credentialRequests"] if r["label"] == "Gmail"]
        kind, = [k for k in plugin["kinds"] if ".gmail.messages@" in k]
        consent.activate(call, plugin, [normal], enabled=True, hosts=HOSTS)
        account = call("CredentialService/CreateCredential", name="Reviewer", type=normal,
                       fields=dict(client_id="fixture", client_secret="sentinel", access="send"))["credential"]["id"]
        mock.oauth.authorize(call, account, "send", AUTH, SCOPE + "send")
        config = dict(operation="sendAndWait", credential=account, to=cutover.EMAIL, text="Please review")
        result = api.run(call, kind, config, [dict(adminUiUrl="https://untrusted.example.test")])
        assert result["status"] == "failed" and "WORMATION_PUBLIC_BASE_URL" in result["error"], result
        assert not mock.calls
    print("Missing worker origin stopped review before sending; workflow input could not supply it")


def reject_retries(call, mock, flows):
    """Block an imported retry setting at both save and draft execution."""
    mock.calls.clear()
    for name, step in [("Review request", "send"), ("Deletion safety check", "delete")]:
        flow = deepcopy(flows[name])
        node, = [n for n in flow["nodes"] if n["id"] == step]
        node["settings"] = {"retry": {"maxAttempts": 2}}
        for rpc, payload in [
            ("FlowService/SaveFlow", dict(flow=flow, expectedDraftVersion=flow["draftVersion"])),
            ("RunService/StartRun", dict(flowId=flow["id"], draft=flow, inputJson="[{}]")),
        ]:
            try:
                call(rpc, **payload)
            except RuntimeError as err:
                assert "Retry on failure" in str(err), err
            else:
                raise AssertionError(f"{rpc} accepted automatic retries for {step}")
        saved = call("FlowService/GetFlow", id=flow["id"])["flow"]
        assert saved["draftVersion"] == flow["draftVersion"] and not mock.calls
    print("Both Gmail action nodes refused automatic retries on save and execution")


def main(args):
    mock = Mailbox()
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryFile() as logs:
        app = dict(applicationId="mail", subscriptionId="inbox", tenantId="00000000-0000-0000-0000-000000000001",
                   package="gmail", kind="gmail.messageReceived", callbackToken=secrets.token_urlsafe(32),
                   verifyToken=secrets.token_urlsafe(20))
        path = Path(work) / "apps.json"
        path.write_text(json.dumps([app]))
        options = {"WORMATION_CALLBACK_APPS_FILE":str(path)}
        with api.tenant(mock, server_options=options, log=logs, trace=True) as call:
            reject_invalid_manifests(call, args.bundle, Path(work))
            kinds, accounts, normal, deletion, flow, activation = install(call, args.bundle, mock)
            pickers(call, mock, kinds, accounts, flow)
            picker_isolation(call, mock, kinds, accounts, flow, activation)
            flows = examples(call, kinds, normal, deletion, args.export_smoke)
            reject_retries(call, mock, flows)
            callback(call, mock, flows["Inbox"], work, options, app)
            for outcome in OUTCOMES:
                review(call, mock, flows["Review request"], outcome)
            lost_review(call, mock, flows["Review request"])
            safety_check(call, mock, flows["Deletion safety check"])
            deletion_access(call, mock, kinds, accounts, activation, normal)
            actions(call, mock, kinds, accounts)
            api.check_second_version(call, args.bundle, activation, flows["Inbox"]["id"])
        logs.seek(0)
        output = logs.read()
        assert output, "No server or worker log captured"
        private = [app["callbackToken"], app["verifyToken"], "sentinel",
                   "reply@example.test", "Invoice review", "subject:invoice"]
        private.extend(prefix + access for prefix in ("access-", "refresh-") for access in SCOPES)
        assert all(value.encode() not in output for value in private), "Sensitive data in the host logs"
        print("Checked server and worker logs for OAuth secrets, callback tokens and private mail")
    missing_review_origin(args.bundle)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=Path("target/gmail-0.4.0.wormation-plugin"))
    parser.add_argument("--export-smoke", action="store_true")
    main(parser.parse_args())
