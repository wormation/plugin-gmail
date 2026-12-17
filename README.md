# Gmail for Wormation

`gmail.messages` lists, retrieves and sends messages in the selected account's
mailbox. Use a Wormation release **newer than v0.32.0** with `http-alternative`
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
It lists at most one message. Each input produces `{status, headers, body}`.
List accepts ordered query pairs such as `q`, repeated `labelIds` and `pageToken`.
Pass `{{ $json.body.nextPageToken }}` to continue when present. For Get
(operation `message`), set Message ID to `{{ $json.body.messages[0].id }}`.

Send posts once per input per attempt. Supply JSON such as
`{"raw":"{{ $json.raw }}"}` with an already base64url-encoded MIME message.
The node does not encode or rewrite `raw`. Disable retries for sends and check
Sent Mail before retrying an uncertain response. Roll back by restoring and
publishing the native revision; this cannot recall mail. Retain dependencies
for pending runs. Keep custom endpoints, bodies above 10 MiB and batches above
1,024 requests native. The worker deadline and output budget span all items.

## Verification

Run `cargo test --locked`, `cargo clippy --locked --all-targets -- -D warnings`,
`sh build.sh`, then `wormation-server plugin pack --manifest manifest.toml --provider-manifest provider.toml --component plugin.wasm --output target/gmail.wormation-plugin`.
Build the matching debug server and run `python3 crates/plugin-host/fixtures/mock_worker.py`
from the core checkout. Here run `python3 -B parity.py --wormation PATH_TO_CORE --provider PATH_TO_GOOGLE_BUNDLE`.
The disposable worker routes OAuth and Gmail requests to loopback. Use
`--bundle PATH --export-smoke smoke.json` for a CI candidate. Add `--migration`
with a matching replacement catalog, and `--marketplace` for published assets.
