import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'

const source = readFileSync(new URL('MessageEvents.gs', import.meta.url), 'utf8')
test('Apps Script uses Gmail metadata, callback delivery and trigger management only', () => {
  const manifest = JSON.parse(readFileSync(new URL('appsscript.json', import.meta.url), 'utf8'))
  assert.deepEqual(manifest.oauthScopes, ['gmail.metadata', 'script.external_request', 'script.scriptapp']
    .map(scope => 'https://www.googleapis.com/auth/' + scope))
  assert.deepEqual(manifest.dependencies.enabledAdvancedServices,
    [{userSymbol:'Gmail', serviceId:'gmail', version:'v1'}])
})
function fixture() {
  const props = { CALLBACK_URL: 'https://admin.example.org/callbacks/gmail/mail/' + 'x'.repeat(40),
    SUBSCRIPTION_ID: 'inbox', ACCOUNT_ID: 'support' }
  const f = { props, calls: [], timers: [], requests: [], status: 200, releases: 0,
    history: () => ({ historyId: '44' }) }
  const context = vm.createContext({
    PropertiesService: { getScriptProperties: () => ({ getProperties: () => ({ ...props }),
      setProperty: (k, v) => { props[k] = v } }) },
    ScriptApp: { getProjectTriggers: () => f.timers, newTrigger: name => ({ timeBased: () => ({
      everyMinutes: n => ({ create() { assert.equal(n, 5); f.timers.push({getHandlerFunction: () => name}) } }),
    }) }) },
    Gmail: { Users: {
      getProfile: () => ({emailAddress: 'fixture@example.com', historyId: '90071992547409932'}),
      History: { list(me, options) {
        assert.equal(me, 'me')
        assert.equal(options.labelId, 'INBOX')
        assert.equal(String(options.historyTypes), 'messageAdded')
        f.requests.push(options)
        return f.history(options)
      } },
    } },
    Utilities: { DigestAlgorithm: {}, Charset: {}, base64EncodeWebSafe: b => b.toString('base64url'),
      computeDigest: (_, text) => createHash('sha256').update(text).digest() },
    LockService: { getScriptLock: () => ({ tryLock: () => !f.busy, releaseLock: () => f.releases++ }) },
    UrlFetchApp: { fetch(url, opts) {
      assert.equal(url, props.CALLBACK_URL)
      assert.equal(opts.followRedirects, false)
      assert.equal(opts.method, 'post')
      f.calls.push(JSON.parse(opts.payload))
      if (!f.status) throw new Error(url)
      return { getResponseCode: () => f.status }
    } },
  })
  vm.runInContext(source, context)
  return Object.assign(f, { scan: context.scanInbox, install: context.installMessageEvents,
    state: () => JSON.parse(props.cursor) })
}
const change = (id, labelIds) => ({ message: { id, threadId:'t1', labelIds, snippet:'private' } })
const page = (...added) => ({historyId: '56', history:[{id:'55', messagesAdded: added}]})

test('baseline, single timer, Inbox filter and minimal delivery', () => {
  const f = fixture()
  f.install()
  assert.equal(f.state().start, '90071992547409932')
  assert.equal(f.requests.length, 0)
  f.history = () => page(change('1', ['SENT']), change('2', ['INBOX']))
  f.install()
  assert.equal(f.timers.length, 1)
  assert.equal(f.state().start, '56')
  assert.deepEqual(f.calls, [{ subscriptionId:'inbox', accountId:'support', change:'received',
    id:'2', threadId:'t1', eventId:'2' }])
})
test('failed delivery retains position, hides URL and retries a stable event', () => {
  const f = fixture()
  f.scan()
  f.history = () => page(change('1'))
  for (const status of [0, 302, 500]) {
    f.status = status
    assert.throws(f.scan, /^Error: Gmail callback failed\./)
    assert.equal(f.state().start, '90071992547409932')
  }
  f.status = 200
  f.scan()
  assert.equal(f.state().start, '56')
  assert.equal(new Set(f.calls.map(JSON.stringify)).size, 1)
  assert.equal(f.releases, 5)
})
test('bounded deliveries resume inside a history record, then advance across empty pages', () => {
  const f = fixture()
  f.scan()
  f.history = o => o.pageToken
    ? {historyId:'60', nextPageToken: String(Number(o.pageToken) + 1)}
    : {...page(...Array.from({length:27}, (_,i) => change(String(i)))), nextPageToken:'1'}
  f.scan()
  assert.equal(f.calls.length, 25)
  f.scan()
  assert.equal(f.calls.length, 27)
  assert.equal(new Set(f.calls.map(v => v.id)).size, 27)
  assert.equal(f.state().token, '4')
  f.history = () => ({historyId:'61'})
  f.scan()
  assert.equal(f.requests.at(-1).pageToken, '4')
  assert.equal(f.state().start, '61')
})
test('no cursor advance on expired history, overlap, source change or invalid endpoint', () => {
  const f = fixture()
  f.install()
  const cursor = f.props.cursor
  f.busy = true
  f.scan()
  assert.equal(f.requests.length, 0)
  f.busy = false
  f.history = () => { throw new Error('expired history') }
  assert.throws(f.scan, /expired history/)
  f.props.ACCOUNT_ID = 'other'
  assert.throws(f.scan, /changed/)
  f.props.CALLBACK_URL = 'http://example.org'
  assert.throws(f.scan, /HTTPS/)
  assert.equal(f.props.cursor, cursor)
})
