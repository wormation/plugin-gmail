"""Verify the Gmail access policy, component and example pins without contacting Google."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tomllib

from parity import AUTH, HOSTS, ORIGIN, SCOPE, TOKEN

ROOT = "/gmail/v1/users/me/"
MAIL = "gmail.messages"
DELETE = "gmail.delete"
INBOX = "gmail.messageReceived"


def access(manifest):
    assert manifest["id"] == "gmail" and manifest["protocol"] == "0.3.0"
    assert sorted(manifest["hosts"]) == HOSTS
    assert not any(manifest.get(k) for k in ("requires_provider", "credential_provider",
                                            "tenant_hosts", "hosts_from_credentials", "http_credential"))
    assert sorted(manifest["credential_bindings"], key=lambda b: b["type"]) == [
        dict(type="deletion", kinds=[DELETE], required=True), dict(type="gmail", kinds=[MAIL], required=True)]
    deletion, ordinary = sorted(manifest["credential_types"], key=lambda c: c["id"])
    assert [deletion["id"], ordinary["id"]] == ["deletion", "gmail"]
    read = ["read", "both", "modify"]
    find = ["pick"]
    lookups = {
        "gmail": {"labels":read, "messages":read, "threads":read, "drafts":["read", "both", "drafts", "modify"]},
        "deletion": {"messages":find, "threads":find},
    }
    lists = {"GET " + r for r in ["messages", "threads", "drafts"]}
    send = {"POST messages/send"}
    drafts = {"GET drafts", "POST drafts", "DELETE drafts"}
    delete = {"DELETE messages", "DELETE threads"}
    permissions = {
        "gmail": {"read": ("readonly", lists), "send": ("send", send), "both": ("readonly send", lists | send),
                  "drafts": ("drafts", drafts), "modify": ("modify", lists | drafts | {"POST messages", "POST threads"})},
        "deletion": {"delete": ("messages.delete", delete), "pick": ("messages.delete messages.readonly", delete)},
    }
    for account, default in [(ordinary, "read"), (deletion, "delete")]:
        auth = account["auth"]
        assert account["origin"] == ORIGIN and auth["kind"] == "oauth2_authorization_code"
        assert auth["authorization_url"] == AUTH and auth["token_url"] == TOKEN + "/token"
        assert auth["offline"] and not auth.get("scope") and not auth.get("routes")
        assert auth["client_id"] == "client_id" and auth["client_secret"] == "client_secret"
        assert {f["name"]: f["secret"] for f in account["fields"]} == {
            "access": False, "client_id": False, "client_secret": True}
        field, = [f for f in account["fields"] if f["name"] == "access"]
        assert field["default"] == default
        expected = permissions[account["id"]]
        assert {o["value"] for o in field["options"]} == {p["value"] for p in auth["permissions"]} == expected.keys()
        for rule in auth["permissions"]:
            scopes, routes = expected[rule["value"]]
            assert rule["scope"] == " ".join(SCOPE + scope for scope in scopes.split())
            assert all(r["path"].startswith(ROOT) for r in rule["routes"])
            assert {r["method"]+" "+r["path"].removeprefix(ROOT) for r in rule["routes"]} == routes
        first, *extra = [dict(path=ROOT+key, access=values) for key, values in lookups[account["id"]].items()]
        assert auth["lookup"] == dict(first, additional=extra)
    common = {"expressions", "batch", "http", "choices:message", "choices:threadId"}
    grants = {MAIL:common | {"http-alternative", "http-body-10m", "dependent-choices",
                             "execution-metadata", "choices:labelId", "choices:draftId"},
              DELETE:common, INBOX:{"callback-trigger"}}
    assert set(manifest["kinds"]) == manifest["execution"].keys() == grants.keys()
    for kind, rule in manifest["execution"].items():
        assert rule["automatic_retry"] is False and set(rule["requires"]) == grants[kind]


def credential_pin(packed, digest, account):
    # Match Manifest::recipes using the host's serialized field order in the bundle.
    contract = [packed["id"], packed["version"], list(bytes.fromhex(digest)),
                packed["credential_types"], packed["credential_bindings"], account]
    data = json.dumps(contract, ensure_ascii=False, separators=(",", ":")).encode()
    return "plugin:" + hashlib.sha256(data).hexdigest()


def examples(version, digest, packed):
    pins = {f"tenantpkg.gmail.{kind}@{version}:{digest}" for kind in (MAIL, DELETE, INBOX)}
    expected = {
        "smoke.json": [["list"]],
        "smoke-actions.json": [["messageReceived", "message"], ["sendAndWait"], ["delete"]],
    }
    for name in ("smoke.json", "smoke-actions.json"):
        operations = []
        for flow in json.loads(Path(name).read_bytes())["flows"]:
            definition = flow["definition"]
            account, = flow["credentials"]
            steps = []
            for node in definition["nodes"]:
                if not node["type"].startswith("tenantpkg."):
                    assert node["type"] in ("trigger.start", "core.approval", "core.noop")
                    continue
                assert node["type"] in pins, f"Stale {name} component pin; regenerate from the tested bundle"
                config = node["config"]
                if ".gmail.messageReceived@" in node["type"]:
                    steps.append("messageReceived")
                    assert config == {"applicationId": "mail", "accountId": "support"}
                    continue
                assert config["credential"] == "rustmation:credential:0"
                delete = ".gmail.delete@" in node["type"]
                if not delete:
                    assert config["operation"] in ("list", "message", "sendAndWait")
                steps.append("delete" if delete else config["operation"])
                if packed:
                    pin = credential_pin(packed, digest, "deletion" if delete else "gmail")
                    assert account["type"] == pin, f"Stale {name} credential pin"
                if delete:
                    assert config["confirmDelete"] is False and config["message"] == "fixture-only"
                if config.get("operation") == "list":
                    assert config["query"] == [{"name": "maxResults", "value": "1"}]
                if config.get("operation") == "message":
                    assert config["message"] == "{{ $json.id }}"
                    assert {"from": "watch", "to": node["id"]} in definition["edges"]
                if config.get("operation") == "sendAndWait":
                    review, = [n for n in definition["nodes"] if n["type"] == "core.approval"]
                    assert review["config"]["approverEmail"] == config["to"] == "fixture@example.test"
                    assert {"from":node["id"], "to":review["id"]} in definition["edges"]
                    for port in ("approved", "rejected", "timeout"):
                        assert {"from": review["id"], "from_port": port, "to": port} in definition["edges"]
                        assert any(n["id"] == port and n["type"] == "core.noop" for n in definition["nodes"])
            operations.append(steps)
        assert sorted(operations) == sorted(expected[name]), f"Unexpected example actions in {name}"


def main(args):
    manifest = tomllib.loads(Path("manifest.toml").read_text())
    assert not Path("provider.toml").exists()
    cargo = tomllib.loads(Path("Cargo.toml").read_text())
    assert manifest["version"] == cargo["package"]["version"]
    assert cargo["dependencies"]["wormation-plugin-sdk"] == {
        "version": "=0.13.0", "features": ["guest-v3", "forms"]}
    access(manifest)
    if args.policy_only:
        return
    packed = None
    if args.bundle:
        raw = args.bundle.read_bytes()
        bundle = json.loads(raw)
        packed = bundle["manifest"]
        access(packed)
        for field in ("version", "credential_types", "credential_bindings"):
            assert packed[field] == manifest[field], f"Bundle differs from source in {field}"
        component = base64.b64decode(bundle["component"], validate=True)
        print("Bundle SHA-256:", hashlib.sha256(raw).hexdigest())
    else:
        component = Path("plugin.wasm").read_bytes()
    subprocess.run(["wasm-tools", "validate"], input=component, check=True)
    wit = subprocess.check_output(["wasm-tools", "component", "wit"], input=component).decode()
    assert "export wormation:node/node@0.3.0;" in wit and "import wasi:" not in wit
    digest = hashlib.sha256(component).hexdigest()
    print("Component SHA-256:", digest)
    # The examples pin the Linux release. A native development build can differ.
    if args.bundle or os.getenv("GITHUB_REF_TYPE") == "tag":
        examples(manifest["version"], digest, packed)
        print("Smoke pins passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bundle", type=Path)
    mode.add_argument("--policy-only", action="store_true")
    main(parser.parse_args())
