# <img src="icons/gmail.svg" width="36" height="36" alt=""> Gmail for Wormation

Use **Gmail** (`gmail.messages`) to find messages, manage drafts and
conversations, reply, send mail or request a decision. **On message received**
starts a flow when new mail reaches the Inbox. **Gmail · Permanent deletion**
uses a separate credential and bypasses Trash.

**Gmail 0.4.0 requires Wormation 0.79.0 or later** with protocol 0.3.
Follow the [0.79.0 migration notes](https://github.com/wormation/wormation/blob/v0.79.0/docker/migrations/v0.79.0.md):
update the servers, let the database migration finish, then update every
worker and the Admin UI. Check that all workers advertise
`host:plugin-oauth-permissions-v5` before enabling Gmail. Install from
the Marketplace or verify the checksum on the [release page](https://github.com/wormation/plugin-gmail/releases/tag/v0.4.0)
before uploading `gmail-0.4.0.wormation-plugin`. This version includes
its own Google credentials. For existing accounts, see [Upgrade and rollback](#upgrade-and-rollback).

## Connect

1. Enable the Gmail API and register Wormation's redirect URI on a Google
   Cloud web client. If the consent screen is in testing, add the mailbox
   owner as a test user.
2. Approve `accounts.google.com` for consent, `oauth2.googleapis.com` for
   exchange and refresh, and `gmail.googleapis.com` for mail and ID searches.
   Enable the plugin and approve the **Gmail** credential. Leave the separate
   deletion credential disabled unless permanent removal is necessary.
3. Choose **Use OAuth app** for a Google client registered under **Admin
   settings → OAuth apps**, or enter the client ID and secret. Select access
   before authorizing the intended mailbox. To change access, create another
   credential. Each scope below starts with `https://www.googleapis.com/auth/`.

| Access | Google scope | Actions |
|---|---|---|
| Read only (default) | `gmail.readonly` | Get and Get many for all resources, all four ID searches |
| Send only | `gmail.send` | Send message and send a review link |
| Read and send | `gmail.readonly` + `gmail.send` | Read, send and reply |
| Manage drafts | `gmail.drafts` | Find, read, create and delete drafts |
| Read, send and modify mail | `gmail.modify` | All ordinary Gmail actions, including labels, read state, Trash and draft changes |
| Delete only (separate credential, default) | `gmail.messages.delete` | Permanently delete a message or thread by ID |
| Delete and find IDs (separate credential) | `gmail.messages.delete` + `gmail.messages.readonly` | Permanent deletion with message and thread searches |

To keep a compatible existing HTTP credential bound to `https://gmail.googleapis.com`,
approve `http-alternative` for `gmail.messages` and select that same credential.
The worker injects authentication. A revoked or unauthorized Google account cannot
fall back to HTTP. Verify mailbox identity before publishing any replacement.

## Find mail and page through results

Select **Message**, **Draft** or **Thread**, then **Get many**. Enter a
Gmail search such as `is:unread newer_than:7d`, a page size (1–500) and,
for messages and threads, an optional label. New editor nodes emit one
reference per match on the requested page. An empty page emits no items.
Connect the corresponding Get action with `{{ $json.id }}`. Use the draft's
own `id` for Get draft; `message.id` identifies the message inside it.

Under **Manage capabilities**, approve each search you need. All lookups
use GET on `gmail.googleapis.com` with the selected Google credential.
You can always type or map an ID without approving a lookup.

| Field | Grant | Path | Search result |
|---|---|---|---|
| Label | `choices:labelId` | `/gmail/v1/users/me/labels` | Label name, type and ID |
| Message ID | `choices:message` | `/gmail/v1/users/me/messages` | Message and thread IDs |
| Draft ID | `choices:draftId` | `/gmail/v1/users/me/drafts` | Draft ID and nested message ID |
| Thread ID | `choices:threadId` | `/gmail/v1/users/me/threads` | Thread ID and snippet |

Search labels by name. The other three searches accept Gmail queries and
show 25 results per page. A snippet can contain private mail. The editor
saves only the selected ID.

![Search unread invoices and choose a label](docs/gmail-search.png)

For example, choose **Thread → Get many**, search `is:unread subject:invoice`
and select the Receipts label. With individual results, each row has a
thread `id` you can map into **Get thread**.

![Three matching conversations in the Output tab, using synthetic mail](docs/gmail-results.png)

Enable **Combine results into one item** for pagination. This also applies
to older configurations without `combineMessages`. Import [smoke.json](smoke.json),
select a read-only credential and run with one input to request a combined
page with at most one message:

```json
{"messages":[{"id":"m1","threadId":"t1"}],"nextPageToken":"again+/="}
```

Additional query pairs accept repeated `labelIds`. Set `q`, `maxResults`
and `pageToken` only once each, in the form or as a query pair.
Pass `{{ $json.nextPageToken }}` to another Get many with the same search
only when a token exists.
For Get (operation `message`), set Message ID to `{{ $json.messages[0].id }}`
after checking the page contains a message. An empty mailbox page is still
one item, even if `messages` is absent. Get preserves `payload.body`, MIME
parts and attachments as returned by Gmail.

![Find a thread by Gmail query and browse the next page](docs/gmail-thread.png)

## Send, reply and manage mail

**Send message** and **Create draft** post once per input. Choose **Plain text**, enter one
recipient address in **To**, an optional subject and a message. The node
encodes UTF-8 mail. For attachments, multiple recipients or existing
workflows, choose **Raw MIME (JSON)** (the fallback when `sendMode` is
absent). Supply JSON such as
`{"raw":"{{ $json.raw }}"}` with an already base64url-encoded MIME message.
The node keeps `raw` intact. For a draft, it wraps the supplied message in
`{"message": …}`. Access the returned message or draft ID as `{{ $json.id }}`.

- **Reply to a message** accepts one input. Select a message or a thread and
  supply plain text. The node reads metadata from Gmail and replies in the
  original thread using its subject, Message-ID and references. In a thread
  it uses the latest non-draft message. It prefers Reply-To, then From, and
  uses To for sent mail. Missing or ambiguous recipients stop the reply.
  Check untrusted senders and reply addresses before automating a response.
- **Add label** and **Remove label** take one label ID. **Mark as read**
  removes `UNREAD`; **Mark as unread** adds it. A thread label or Trash
  change applies to the whole conversation. Use **Move to Trash** and
  **Restore from Trash** for recoverable removal.
- **Delete draft permanently** and the separate **Gmail · Permanent deletion**
  node require a single input and explicit confirmation. Check the mailbox,
  resource and ID first. Deleting a thread removes every message in it. The
  deletion node has separate `choices:message` and `choices:threadId` grants.
  Successful empty responses produce `{}` in direct mode.

Keep **Retry on failure** disabled on both Gmail action nodes. Earlier
items can succeed before a failure.
Check the mailbox before repeating a write after a lost acknowledgement,
timeout or output error.

## Send and wait for response

Set `WORMATION_PUBLIC_BASE_URL` to the HTTPS Admin UI origin on the server
and workers, for example `https://flows.example.org`. Use HTTP only for
loopback tests. Choose **Send and wait for response (with Approval)**, enter
the reviewer's address and message, and connect **Approval** immediately
after Gmail. Set the same reviewer in Approval, add a prompt and timeout,
and connect its decision outputs.

Gmail uses the first input to send one `/approvals?run=…` link per batch
and passes the original items through. Approval pauses the run until a
signed-in reviewer decides or it times out. Without that node the run
continues immediately. Replies to the email do not resume the run.

The **Review request** example in [smoke-actions.json](smoke-actions.json)
uses a one-hour timeout. It sends the original items to exactly one branch:
`approved`, `rejected` or `timeout`. Replace each branch's **No Operation**
node with the steps you want to run for that outcome. Keep any action that
needs permission on `approved` alone.

## On message received

The trigger (`gmail.messageReceived`) uses a private, time-driven Google
Apps Script. The script runs as the mailbox owner and has separate consent
for Gmail metadata, callback delivery and timer management.

1. Approve `callback-trigger`. Add an entry like this to the private
   `WORMATION_CALLBACK_APPS_FILE` on every API server. Replace both secrets
   with independent random values and use the actual tenant ID.

   ```json
   [{
     "package": "gmail", "kind": "gmail.messageReceived",
     "applicationId": "mail", "subscriptionId": "inbox",
     "tenantId": "00000000-0000-0000-0000-000000000001",
     "callbackToken": "<32–128 random URL-safe characters>",
     "verifyToken": "<16–128 random bytes as text>"
   }]
   ```

2. Restart the API servers. Forward `/callbacks/` over HTTPS and exclude
   those paths from access logs. Link one mailbox alias with
   `wormation-server callback-account --package gmail --app mail --account support link`.
3. Set **Callback application ID** to `mail` and **Mailbox alias** to
   `support`. Connect **Get message** with `{{ $json.id }}` and read access
   to this mailbox. Publish and activate the flow before installing the timer.
4. In a private standalone Apps Script project, copy [MessageEvents.gs](MessageEvents.gs)
   and [appsscript.json](appsscript.json) including the advanced Gmail v1 service.
   Set Script Properties `ACCOUNT_ID=support`, `SUBSCRIPTION_ID=inbox` and
   `CALLBACK_URL=https://your-host/callbacks/gmail/mail/<callbackToken>`.
   Keep the URL secret. Run `installMessageEvents` as the mailbox owner.
5. The first run records a history baseline. Subsequent scans run every
   five minutes, reading up to four pages and delivering up to 25 new Inbox
   events. A failed delivery retains its position. The host ignores duplicate
   events for 24 hours. Remove the timer and use `unlink` to stop delivery.

The unsigned event produces only `id`, `threadId`, `applicationId`,
`accountId` and `verified: false`. Treat IDs as untrusted. Check the sender,
labels and other conditions on the authenticated Get result before acting.
Avoid retaining sensitive message bodies in execution history.

## Examples and troubleshooting

[smoke-actions.json](smoke-actions.json) contains three independent flows.
Map the credentials on import:

| Flow | Access | Expected result |
|---|---|---|
| Inbox | Read only | The linked `support` alias triggers **Get message** with the received ID. |
| Review request | Send only | Replace `fixture@example.test` in both Gmail and Approval with the same test reviewer before running. One review email leads to one decision branch. |
| Deletion safety check | Separate deletion credential | Keep the synthetic ID `fixture-only` and leave confirmation unchecked. The run deliberately fails before any Gmail request. Skip this example if deletion is disabled. |

| Symptom | What to check |
|---|---|
| Unknown `additional` field or worker upgrade warning | Upgrade the server, migration, workers and release tools together. |
| Consent fails, 401 or refresh is revoked | Check the web client, exact redirect URI and test-user list. Reconnect the credential. |
| 403 or missing ID searches | Enable the Gmail API, review the field grant and use a credential with the required access. Send-only credentials cannot search. |
| 404 or empty results | Verify the mailbox, resource ID and query. Use a thread ID for a thread and a draft ID for a draft. |
| 429 or service error (5xx) | Wait before retrying reads, reduce page size and check quotas. Inspect the mailbox before repeating any write. |
| No incoming mail | Check the active flow, callback grant, linked alias and Apps Script executions. Reconcile missed mail if Gmail history expired, then clear the `cursor` property and run `scanInbox` to set a fresh baseline. |
| No review email or the run continues | A missing worker UI origin prevents sending. Check `WORMATION_PUBLIC_BASE_URL` on every worker, the reviewer account and the connection to Approval. |

Maintainer: Christian Münch. [Report an issue](https://github.com/wormation/plugin-gmail/issues)
with the plugin and Wormation versions. Omit tokens, callback URLs and private mail.

## Upgrade and rollback

1. Keep the prior version, provider, credentials and grants available for
   pinned flows and queued runs. Enable 0.4.0, authorize its credential
   and select it in a draft. The output changes below apply to 0.1.0 upgrades.
   The native replacement catalog still targets 0.1.0.
2. Review the upgrade in a draft. If a saved node has `baseUrl`, verify that
   it is the standard Gmail origin and remove that setting in the draft.
   The plugin now fixes the origin. Disable **Retry on failure** if the old
   node used it. Query pairs and mapped page tokens can stay in place.
   For 0.1.0, either update expressions such as
   `{{ $json.body.messages[0].id }}` → `{{ $json.messages[0].id }}` or check
   **Raw data (full response)** (`useRawData: true`) for one redacted
   `{status, headers, body}` per successful input. This setting only changes
   output. Omission and `false` select direct output; use a JSON boolean.
3. Check downstream action counts with read-only data. With combined output a
   top-level array produces one item per entry in order; `[]` skips downstream
   actions. Objects retain all fields. Other array entries and scalar replies
   use `value`; a top-level null or empty reply yields `{}`. Full mode keeps
   arrays intact. Save and reopen the draft and publish only after approval.
4. To roll back, restore and publish the previous revision. Do not replay
   writes. Rolling back cannot recall sent mail.

Before downgrading **Wormation** below 0.79.0, migrate any remaining flows
and drain queued runs that use the new picker definitions. Remove the
affected plugin versions and development links. Older hosts cannot read
`lookup.additional`.

The API origin is fixed. Keep plain text within 5 MiB after newline
normalization, encoded requests and responses within 10 MiB and batches
within 1,024 requests. Direct output is limited to 100,000 items and 16 MiB of serialized
JSON across all windows. Overflow fails the execution. The worker deadline
and output limits also apply in both modes.

## Verification

Use SDK 0.13.0 with `guest-v3` and `forms`, Rust 1.99.0 with the
`wasm32-unknown-unknown` target and wasm-tools 1.264.0. Use `build.sh`
to normalize the Cargo registry and Rust source paths embedded in the
component. Use a Wormation 0.79.0 or later packer and a fresh output path.

```sh
cargo fmt --check
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
node --test sender.test.mjs
sh build.sh
python3 -B check.py
../../wormation/target/debug/wormation-server plugin pack --manifest manifest.toml \
  --component plugin.wasm --output target/gmail-0.4.0.wormation-plugin
```

The examples pin the Linux x86-64 release component and credential IDs.
Other build platforms can produce different bytes. For the checks below,
set `BUNDLE` to the downloaded `gmail-candidate` CI artifact or published
`.wormation-plugin` file. A local package with identical bytes also works.

The local `plugin test` command rejects packages with callback triggers.
Test this bundle in a disposable tenant. Build the matching debug server
and run `python3 crates/plugin-host/fixtures/mock_worker.py` from a clean
core checkout (add `--working-tree` to test local host changes). With
Docker, Admin UI dependencies and Playwright Chromium available, run here:

```sh
python3 -B check.py --bundle "$BUNDLE"
python3 -B parity.py --bundle "$BUNDLE"
python3 -B actions_test.py --bundle "$BUNDLE"
uv run --with playwright python -B editor_test.py --bundle "$BUNDLE" --images docs
```

The disposable worker routes OAuth and Gmail requests to loopback. The
tests install the bundle, import the flows, exercise each action and
check the editor with synthetic mail. The browser test opens the emailed
review link and confirms a decision. The installed tests also exercise
rejection, timeout, a missing worker UI origin, lost acknowledgements,
retry settings, deletion access revoked mid-run and callback account unlinking.

For upgrade and rollback, `parity.py --upgrade-only --previous PATH` uses
its own disposable tenant, checks the previous bundle digest and permits
only read-only OAuth and the expected Gmail list request. Use the original
three-host 0.3.0 local candidate for development. The published predecessor
test requires a separate maintainer exception for the retired provider,
the exact GitHub release assets and a pre-retirement server:

```sh
WORMATION_PREVIOUS_SERVER=/path/to/0.76.0/wormation-server \
  python3 -B parity.py --upgrade-only \
  --previous /path/to/gmail-0.2.0.wormation-plugin \
  --legacy-provider /path/to/google-0.1.0.wormation-plugin
```

Only the three Gmail hosts are approved in this fixture. Never enable the
legacy packages on the live bench. Run the same check with the published
replacement passed as `--bundle PATH` before recording upgrade evidence.

When the component changes, download the Linux candidate and regenerate
pins with `parity.py --export-smoke smoke.json` and `actions_test.py --export-smoke`
using `--bundle PATH`. Repeat both without exporting and run `check.py --bundle PATH`.
Commit the examples and require a successful CI run before tagging.
Keep CI and the release workflow pinned to the same reviewed commit of
[plugin-release-action](https://github.com/wormation/plugin-release-action/releases/tag/v1.23.0).
Version 1.23.0 uses the Wormation 0.79.0 packer and independent verifier
needed for `lookup.additional`. To check a published release in a disposable
tenant, use `parity.py --marketplace --bundle PATH` with the downloaded
asset. This compares the Marketplace preview and installed origin with
the file and uses simulated Google services. A catalog rating requires
separate verification with a dedicated mailbox.
