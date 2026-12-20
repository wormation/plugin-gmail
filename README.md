# Gmail for Wormation

`gmail.messages` lists, retrieves and sends messages in the selected account's
mailbox. Use **Wormation v0.33.0 or later** with `http-alternative`
support on every server and worker, and activate protocol 0.3. Verify both
bundle checksums against their release digests.

## Connect

Install [Google credentials v0.1.0](https://github.com/wormation/credential-provider-google/releases/tag/v0.1.0)
first, then Gmail. Approve only `accounts.google.com`, `oauth2.googleapis.com`
and `gmail.googleapis.com`. For Google consent, enable the Gmail API, register
Wormation's redirect URI with your Google Cloud web client and approve the
needed types on both packages:

- `gmail_read`: `https://www.googleapis.com/auth/gmail.readonly` for List and Get.
- `gmail_send`: `https://www.googleapis.com/auth/gmail.send` for Send only.

Create and authorize separate credentials for the intended mailbox. Explicitly
link each account under **Manage capabilities → Reuse existing credentials**
for this Gmail version. These accounts need no HTTP alternative grant.

To keep a compatible existing HTTP credential bound to `https://gmail.googleapis.com`,
approve `http-alternative` for `gmail.messages` and select that same credential.
The worker injects authentication. A revoked or unlinked Google account cannot
fall back to HTTP. Verify mailbox identity before publishing any replacement.

## Use

Import `smoke.json`, bind a linked read account and run with one input item.
It lists at most one message. Gmail **0.2.0** returns the page, message or
send receipt directly. For example, List can return one item like this:

```json
{"messages":[{"id":"m1","threadId":"t1"}],"nextPageToken":"again+/="}
```

List accepts ordered query pairs such as `q`, repeated `labelIds` and `pageToken`.
Pass `{{ $json.nextPageToken }}` to another List only when a token exists.
For Get (operation `message`), set Message ID to `{{ $json.messages[0].id }}`
after checking the page contains a message. An empty mailbox page is still
one item, even if `messages` is absent. Get preserves `payload.body`, MIME
parts and attachments as returned by Gmail.

Send posts once per input per attempt. Supply JSON such as
`{"raw":"{{ $json.raw }}"}` with an already base64url-encoded MIME message.
The node does not encode or rewrite `raw`. Access the receipt as `{{ $json.id }}`.
Disable retries for Send. If the acknowledgement is lost or output processing
fails, verify Sent Mail before considering another attempt.

## Breaking change from 0.1.0

1. Keep the prior version, provider, credentials and grants available for
   pinned flows and queued runs. Enable and authorize 0.2.0 separately.
   The native replacement catalog still targets 0.1.0.
2. Review the upgrade in a draft. Either update expressions such as
   `{{ $json.body.messages[0].id }}` → `{{ $json.messages[0].id }}` or check
   **Raw data (full response)** (`useRawData: true`) for one redacted
   `{status, headers, body}` per successful input. This setting only changes
   output. Omission and `false` select direct output; use a JSON boolean.
3. Check downstream action counts with read-only data. In direct mode a
   top-level array produces one item per entry in order; `[]` skips downstream
   actions. Objects retain all fields. Other array entries and scalar replies
   use `value`; a top-level null or empty reply yields `{}`. Full mode keeps
   arrays intact. Save and reopen the draft and publish only after approval.
4. To roll back, restore and publish the previous revision. Do not replay
   writes. Rolling back cannot recall sent mail.

Keep custom endpoints, bodies above 10 MiB and batches above 1,024 requests
native. Direct output is limited to 100,000 items and 16 MiB of serialized
JSON across all windows. Overflow fails the execution. The worker deadline
and output limits also apply in both modes.

## Verification

Use SDK 0.3.0 with `guest-v3` and `forms`. Check the export is
`wormation:node/node@0.3.0`. Pack to a fresh path with the pinned provider.

```sh
cargo fmt --check
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
sh build.sh
wasm-tools component wit plugin.wasm
wormation-server plugin pack --manifest manifest.toml --provider-manifest provider.toml \
  --component plugin.wasm --output target/gmail.wormation-plugin
```

Build the matching debug server and run `python3 crates/plugin-host/fixtures/mock_worker.py`
from the core checkout. With Docker available, run here:

```sh
python3 -B parity.py --wormation PATH_TO_CORE --provider PATH_TO_GOOGLE_BUNDLE \
  --previous PATH_TO_RELEASED_GMAIL_0.1.0_BUNDLE
```

The disposable worker routes OAuth and Gmail requests to loopback. The test
imports the smoke flow, saves and reopens both output modes, and checks
requests, results and failure behavior. `--previous` adds read-only upgrade
and rollback checks; add `--migration` to test the old catalog separately.
Use `--bundle PATH --export-smoke smoke.json` to refresh a candidate pin,
then rerun without `--export-smoke`. Use `--marketplace` for published assets.
