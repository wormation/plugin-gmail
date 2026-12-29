"""Check the installed Gmail forms in Chromium against the disposable worker."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import urllib.request
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from actions_test import Mailbox, ROOT, api, cutover, examples, install, review


class EditorMailbox(Mailbox):
    def __call__(self, method, path, headers, raw):
        response = super().__call__(method, path, headers, raw)
        if method == "GET" and urlsplit(path).path == ROOT + "threads" and self.calls[-1][2].get("labelIds"):
            return 200, {"threads": [
                {"id": "t1", "snippet": "Invoice 1042 · Office supplies"},
                {"id": "t2", "snippet": "Invoice 1043 · Shipping"},
                {"id": "t3", "snippet": "Invoice 1044 · Printing"},
            ]}
        return response


def check(page, base, call, kinds, accounts, images, mock, review_flow):
    def open_form(title, kind, access=None, **config):
        flow = call("FlowService/CreateFlow", name=title)["flow"]
        if access:
            config["credential"] = accounts[access]
        node = dict(id="mail", type=kinds[kind], x=300, y=100, configJson=json.dumps(config))
        if kind == "messageReceived":
            flow["nodes"] = [node]
        else:
            flow["nodes"][0].update(x=60, y=100)
            flow["edges"] = [{"from":flow["nodes"][0]["id"], "to":"mail"}]
            flow["nodes"].append(node)
        call("FlowService/SaveFlow", flow=flow, expectedDraftVersion=flow["draftVersion"])
        # The editor keeps a gRPC stream open, so wait for the saved tile.
        page.goto(base + "/flows/" + flow["id"], wait_until="domcontentloaded")
        page.locator('.vue-flow__node[data-id="mail"] .node-tile').dblclick()
        page.get_by_role("tab", name="Parameters").wait_for()
        return flow["id"]

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    def field_value(value):
        page.wait_for_function("v => Array.from(document.querySelectorAll('input')).some(i => i.value === v)",
                               arg=value)

    def select_resource(name):
        page.get_by_role("combobox", name="Resource").click()
        page.get_by_role("option", name=name, exact=True).click()

    def select_operation(name, choices):
        button("Operation").click()
        options = page.get_by_role("listbox").get_by_role("option")
        options.first.wait_for()
        assert set(options.all_text_contents()) == choices
        page.get_by_role("option", name=name, exact=True).click()

    def screenshot(name, target):
        if images:
            page.locator('[data-sonner-toast]').first.wait_for(state="hidden")
            target.scroll_into_view_if_needed()
            page.screenshot(path=images / name, animations="disabled")

    def save():
        button("Save draft*").click()
        button("Save draft").wait_for()

    def saved_config(flow_id):
        flow = call("FlowService/GetFlow", id=flow_id)["flow"]
        gmail, = [node for node in flow["nodes"] if node["type"] == kinds["messages"]]
        assert any(edge["to"] == gmail["id"] for edge in flow["edges"])
        return json.loads(gmail["configJson"])

    credential = page.locator('[role="combobox"][id$="-credential"]')
    resource_menu = page.get_by_role("combobox", name="Resource")

    def check_order():
        credential.wait_for()
        resource_menu.wait_for()
        assert credential.count() == 1
        assert credential.bounding_box()["y"] < resource_menu.bounding_box()["y"] < button("Operation").bounding_box()["y"]
        assert credential.evaluate("(el, next) => !!(el.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING)",
                                   resource_menu.element_handle())

    page.goto(base + "/login")
    page.get_by_label("Email", exact=True).fill(cutover.EMAIL)
    page.get_by_label("Password", exact=True).fill(cutover.PASSWORD)
    button("Sign in").click()
    page.wait_for_url("**/flows")
    # Build the read flow through the same controls used by a new operator.
    button("New flow").click()
    button("Add a node after Start").click()
    page.get_by_role("combobox", name="Search nodes").fill("Gmail")
    title = "Gmail · " + kinds["messages"].split("@")[1].split(":")[0]
    page.get_by_role("option").filter(has_text=title).click()
    page.get_by_role("textbox", name="Flow name").fill("Find unread invoices")
    check_order()
    credential.click()
    page.get_by_role("option", name="Gmail read", exact=True).click()
    button("Expand node details").click()
    button("Restore sidebar").wait_for()
    check_order()
    button("Restore sidebar").click()
    select_operation("Get many", {"Get many", "Get message", "Add label", "Remove label",
                                   "Mark as read", "Mark as unread", "Reply to a message", "Send message",
                                   "Send and wait for response (with Approval)", "Move to Trash", "Restore from Trash"})
    assert not page.get_by_role("checkbox", name="Combine results into one item").is_checked()
    select_resource("Thread")
    query = "is:unread subject:invoice"
    page.get_by_placeholder("is:unread newer_than:7d").fill(query)
    page.get_by_placeholder("100", exact=True).fill("25")
    save()
    flow_id = page.url.rsplit("/", 1)[1]
    button("Fit View").click()
    button("Look up Label").click()
    button("Receipts · user · Label_7").wait_for()
    screenshot("gmail-search.png", button("Inbox · system · INBOX"))
    button("Receipts · user · Label_7").click()
    field_value("Label_7")
    save()
    cfg = saved_config(flow_id)
    assert cfg["credential"] == accounts["read"] and cfg["labelId"] == "Label_7"
    assert cfg["resource"] == "threads" and cfg["combineMessages"] is False
    page.reload(wait_until="domcontentloaded")
    page.locator(".rm-node").filter(has_text=title).locator(".node-tile").dblclick()
    field_value("Label_7")
    credential.filter(has_text="Gmail read").wait_for()
    mock.calls.clear()
    button("Execute").click()
    page.get_by_test_id("status").filter(has_text="succeeded").first.wait_for()
    page.get_by_role("tab", name="Output", exact=True).click()
    output = page.get_by_role("tabpanel", name="Output", exact=True)
    for tid in ["t1", "t2", "t3"]:
        output.get_by_role("cell", name=tid, exact=True).wait_for()
    assert mock.calls == [("GET", "threads", {"q": [query], "labelIds": ["Label_7"], "maxResults": ["25"]},
                           None, "read")]
    screenshot("gmail-results.png", output.get_by_role("cell", name="t3", exact=True))
    print("New Gmail flow saved, reopened and executed in Chromium with three thread results")
    for resource, operation, label, name in [
        ("threads", "thread", "Thread ID", "t1 · Invoice"),
        ("drafts", "draft", "Draft ID", "r-draft · m2"),
        ("messages", "message", "Message ID", "m1 · t1"),
    ]:
        key = {"threads": "threadId", "drafts": "draftId", "messages": "message"}[resource]
        flow_id = open_form("Find an invoice", "messages", "read", resource=resource, operation=operation,
                            **{key: name.split(" · ")[0]})
        button("Look up " + label).click()
        button(name).wait_for()
        if resource == "threads":
            screenshot("gmail-thread.png", button("Next page"))
        button("Next page").click()
        page.get_by_role("button", name="second ·", exact=False).click()
        field_value("second")
        save()
        cfg = saved_config(flow_id)
        assert cfg[key] == "second" and cfg["credential"] == accounts["read"]
        assert "page+/=" not in json.dumps(cfg) and "continuation" not in cfg
    open_form("Request a decision", "messages", "send", operation="sendAndWait",
              to="reviewer@example.test", subject="Review this invoice", text="Please check the total.")
    field_value("reviewer@example.test")
    assert not page.get_by_text("JSON payload", exact=True).count()
    assert not page.get_by_text("Raw data (full response)", exact=True).count()
    open_form("Manage a draft", "messages", "drafts", resource="drafts", operation="deleteDraft",
              draftId="r-draft")
    drafts = {"Get many", "Get draft", "Create draft", "Delete draft permanently"}
    confirm = page.get_by_role("checkbox", name="Permanently delete this draft")
    confirm.check()
    select_operation("Get draft", drafts)
    assert not confirm.count()
    select_operation("Delete draft permanently", drafts)
    assert not confirm.is_checked()
    select_resource("Thread")
    assert not confirm.count()
    select_operation("Get thread", {"Get many", "Get thread", "Add label", "Remove label", "Reply to a message",
                                    "Move to Trash", "Restore from Trash"})
    button("Look up Thread ID").wait_for()
    open_form("Review a deletion", "delete", "pick", resource="threads", threadId="t1")
    button("Look up Thread ID").wait_for()
    delete = page.get_by_role("checkbox", name="Permanently delete this message or thread")
    delete.check()
    select_resource("Message")
    button("Look up Message ID").wait_for()
    assert not delete.is_checked()
    open_form("Watch the Inbox", "messageReceived", applicationId="mail", accountId="support")
    field_value("support")
    assert not credential.count()
    print("Gmail form fields, four pickers, next page, review, deletion and trigger passed")

    def approve(link):
        # The fixture exposes the API and Vite on separate loopback ports.
        # review() has already checked the complete URL against the run and API origin.
        page.goto(base + link.removeprefix(call.url), wait_until="domcontentloaded")
        page.get_by_role("heading", name="Approve the invoice?", exact=True).wait_for()
        page.get_by_role("radio", name="Approve").check()
        button("Review decision").click()
        button("Confirm Approve").click()
        page.get_by_text("Approved", exact=True).first.wait_for()

    review(call, mock, review_flow, "approved", decide_in_browser=approve)


def main(args):
    mock = EditorMailbox()
    with api.tenant(mock) as call, tempfile.TemporaryDirectory() as cache:
        kinds, accounts, normal, deletion, *_ = install(call, args.bundle, mock)
        flows = examples(call, kinds, normal, deletion, False)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        ui = api.ROOT / "admin-ui"
        # Isolate the optimizer and API proxy from a running developer instance.
        launch = """
          import {createServer} from 'vite';
          const server = await createServer({cacheDir:process.env.TEST_CACHE, logLevel:'error',
            server:{host:'127.0.0.1', port:Number(process.env.TEST_PORT), strictPort:true}});
          await server.listen();
        """
        with subprocess.Popen(["node", "--input-type=module", "-e", launch],
                              env=dict(os.environ, WORMATION_API=call.url, TEST_PORT=str(port), TEST_CACHE=cache),
                              cwd=ui, stdout=subprocess.DEVNULL) as vite:
            try:
                cutover.ready(lambda: urllib.request.urlopen(base, timeout=1).status == 200, vite)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page(viewport={"width":1720,"height":1260}, color_scheme="light")
                    page.set_default_timeout(10000)
                    try:
                        check(page, base, call, kinds, accounts, args.images, mock, flows["Review request"])
                    except Exception:
                        print(page.locator("body").inner_text()[-1400:])
                        raise
                    finally:
                        browser.close()
            finally:
                vite.terminate()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=Path("target/gmail-0.4.0.wormation-plugin"))
    parser.add_argument("--images", type=Path, help="Capture local screenshots with synthetic data")
    main(parser.parse_args())
