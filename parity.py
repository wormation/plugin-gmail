"""Exercise installed gmail against the disposable loopback worker."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

ORIGIN = 'https://gmail.googleapis.com'
AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN = 'https://oauth2.googleapis.com'
HOSTS = ['accounts.google.com', 'gmail.googleapis.com', 'oauth2.googleapis.com']
SCOPE = 'https://www.googleapis.com/auth/gmail.'
PATH = '/gmail/v1/users/me/messages'
LOCAL_BUNDLE = Path('target/gmail-0.4.0.wormation-plugin')
ITEM = dict(id='18cabc123', search='from:me is:unread & café', cursor='next+/=',
            payload=dict(raw='VG86IGFAZXhhbXBsZS5pbnZhbGlkDQoNCmhp', threadId='t1'))
LIST = dict(query=[dict(name='q', value='{{ $json.search }}'),
                   dict(name='labelIds', value='INBOX'), dict(name='labelIds', value='STARRED'),
                   dict(name='pageToken', value='{{ $json.cursor }}')])
GET = dict(operation='message', message='{{ $json.id }}')
SEND = dict(operation='send', body='{{ $json.payload }}')
PAGE = dict(messages=[dict(id='m1', threadId='t1')], nextPageToken='again+/=')
MESSAGE = dict(id='m1', snippet='hello', payload=dict(body=dict(size=0),
               parts=[dict(mimeType='text/plain', body=dict(data='SGk=', size=2))]))
RECEIPT = dict(id='sent', threadId='t1')
PREVIOUS = {
    '0.1.0': 'ff3345cea1a6c064513aa606f3a0caa847c85cea5cd6febf198d3a70bfa08b9c',
    '0.2.0': '81aa5a970501cd3f1ceab394a1ccdd94791e14ea5ef485ef30c975001d7872fa',
    '0.3.0': 'c4d60be814f61d306008ac58d4b38087438634509f68d76282fb13a89a40e5e2',  # local
}
PROVIDER = '2a276e03fdf9f526aeba85888981c404c7b7de1fda3602984f3674ac4e98e8c5'


def smoke_flow(kind, recipe):
    return {'format': 1, 'variables': {}, 'flows': [{
        'key': '2cc656e5-03d7-4155-9815-e29ecf801593', 'name': 'Gmail · list messages',
        'credentials': [{'type': recipe, 'name': 'Gmail readonly smoke account'}],
        'settings': {'tags': ['node-smoke-test']},
        'definition': {'edges': [{'from': 'start', 'to': 'read'}], 'nodes': [
            {'id': 'start', 'type': 'trigger.start', 'position': {'x': 0, 'y': 0}, 'config': {}},
            {'id': 'read', 'type': kind, 'position': {'x': 270, 'y': 0},
             'config': {'operation': 'list', 'credential': 'rustmation:credential:0',
                        'query': [{'name': 'maxResults', 'value': '1'}]}}
        ]}}]}


def run_flow(call, flow, nodes, *, stored=False, item=None):
    request = {} if stored else {'draft': flow}
    run = call('RunService/StartRun', flowId=flow['id'], inputJson=json.dumps([item or {}]), **request)['runId']
    call('RunService/WatchRun', runId=run)
    state = call('RunService/GetRun', runId=run)['state']['run']
    assert state['status'] == 'succeeded', state.get('error')
    if stored:
        assert not state.get('draft') and state['flowVersion'] == flow['draftVersion']
    return [json.loads(call('RunService/GetNodeData', runId=run, nodeId=node,
                            side='DATA_SIDE_OUTPUT')['itemsJson']) for node in nodes]


def check_draft(call, saved, calls, kind, account):
    # Execute the actual imported smoke flow, then extend the draft with two readers.
    calls.clear()
    assert run_flow(call, saved, ['read']) == [[PAGE]]
    assert [c[1] for c in calls] == [PATH + '?maxResults=1']
    read, = [n for n in saved['nodes'] if n['type'] == kind]
    for full in (False, True):
        prefix = '$json.body.' if full else '$json.'
        read['configJson'] = json.dumps(dict(json.loads(read['configJson']), useRawData=full))
        get = dict(operation='message', message='{{ ' + prefix + 'messages[0].id }}')
        more = dict(query=[dict(name='pageToken', value='{{ ' + prefix + 'nextPageToken }}')])
        for node, config in [('get', get), ('more', more)]:
            step = dict(id=node, type=kind, configJson=json.dumps(dict(config, credential=account)))
            if not full:
                saved['nodes'].append(step)
                saved['edges'].append({'from': 'read', 'to': node})
            else:
                next(n for n in saved['nodes'] if n['id'] == node).update(step)
        call('FlowService/SaveFlow', flow=saved, expectedDraftVersion=saved['draftVersion'])
        saved = call('FlowService/GetFlow', id=saved['id'])['flow']
        read = next(n for n in saved['nodes'] if n['id'] == 'read')
        assert json.loads(read['configJson'])['useRawData'] is full
        calls.clear()
        page, message, more = run_flow(call, saved, ['read', 'get', 'more'])
        assert len(page) == 1 and (page[0]['body'] if full else page[0]) == PAGE
        assert message == [MESSAGE] and more == [PAGE]
        assert calls[0][1] == PATH + '?maxResults=1'
        assert sorted(c[1] for c in calls[1:]) == [PATH + '/m1', PATH + '?pageToken=again%2B%2F%3D']
    print('Imported read smoke and reopened List → Get / next page drafts passed', flush=True)


def check_grant(plugin, read):
    assert sorted(plugin['approvedHosts']) == HOSTS and plugin['approvedTypes'] == [read]
    assert not plugin.get('allowCredential') and not any(op.get('approved') for op in plugin.get('operations', []))


def read_account(call, oauth, recipe, name, **fields):
    account = call('CredentialService/CreateCredential', type=recipe, name='Gmail ' + name,
                   fields=dict(client_id='fixture', client_secret='sentinel', **fields))['credential']['id']
    oauth.authorize(call, account, name, AUTH, SCOPE+'readonly')
    return account


def seed_previous(call, args, oauth, legacy):
    if legacy:
        provider = api.install(call, args.legacy_provider)
        read, = [r['id'] for r in provider['credentialRequests'] if SCOPE+'readonly' in r['strategy']]
        check_grant(consent.activate(call, provider, [read], hosts=HOSTS), read)
        account = read_account(call, oauth, read, 'previous')
        old = api.install(call, args.previous)
        assert old['providerPin'] == provider['providerPin'] and len(old['requestedHosts']) == 6
        linked, = [r['id'] for r in old['credentialRequests'] if SCOPE+'readonly' in r['strategy']]
        check_grant(consent.link(call, old, account, hosts=HOSTS), linked)
        config = dict(operation='list', credential=account,
                      query=[*LIST['query'], dict(name='maxResults', value='1')])
    else:
        old = api.install(call, args.previous)
        assert sorted(old['requestedHosts']) == HOSTS and not old.get('providerPin')
        recipe, = old['credentialRequests']
        check_grant(consent.activate(call, old, [recipe['id']], enabled=True, hosts=HOSTS), recipe['id'])
        account = read_account(call, oauth, recipe['id'], 'previous')
        config = dict(operation='list', credential=account, search='{{ $json.search }}',
                      maxResults='1', labelId='INBOX', pageToken='{{ $json.cursor }}')
    source, = old['kinds']
    flow = call('FlowService/CreateFlow', name='Gmail read upgrade')['flow']
    start, = flow['nodes']
    flow['nodes'].append(dict(id='read', type=source, configJson=json.dumps(config)))
    flow['edges'] = [{'from': start['id'], 'to': 'read'}]
    saved = call('FlowService/SaveFlow', flow=flow, expectedDraftVersion=flow['draftVersion'])['flow']
    pinned = call('VersionService/PublishFlow', flowId=flow['id'], expectedDraftVersion=saved['draftVersion'],
                  expectedPublishedVersion=saved.get('publishedVersion', '0'))['flow']
    return pinned, config, source


def upgrade(call, previous, kind, account, calls, check_read):
    """Review a pinned read draft, apply its patch and restore the old publication."""
    before, config, source = previous
    flow = call('FlowService/GetFlow', id=before['id'])['flow']
    assert flow['nodes'] == before['nodes'] and flow['publishedVersion'] == before['publishedVersion']
    assert flow['draftVersion'] == before['draftVersion'] and config['credential'] != account

    def publish(draft):
        return call('VersionService/PublishFlow', flowId=flow['id'], expectedDraftVersion=draft['draftVersion'],
                    expectedPublishedVersion=draft.get('publishedVersion', '0'))['flow']

    original = flow['publishedVersion']
    initial_count = len(calls)
    check_read(flow, source)
    config = dict(config, credential=account)
    selection = [dict(nodeId='read', source=source, target=kind, configJson=json.dumps(config))]
    review = call('FlowService/ReviewPluginUpgrade', flow=flow, savedDraft=True, selection=selection)
    assert len(calls) == initial_count + 1 and review.get('patch'), review.get('diagnostics')
    diagnostic, = review['diagnostics']
    assert diagnostic['status'] == 'Ready' and review['review']
    patch, = review['patch']
    assert patch['target'] == kind and json.loads(patch['configJson']) == config
    saved = call('FlowService/ApplyPluginUpgrade', flowId=flow['id'], draftVersion=flow['draftVersion'],
                 selection=selection, review=review['review'])
    flow = call('FlowService/GetFlow', id=before['id'])['flow']
    assert flow['draftVersion'] == saved['draftVersion'] and flow['publishedVersion'] == original
    read, = [n for n in flow['nodes'] if n['id'] == 'read']
    assert read['type'] == kind and json.loads(read['configJson']) == config
    check_read(flow, kind)
    flow = publish(flow)
    assert flow['publishedVersion'] == flow['draftVersion'] != original
    check_read(flow, kind)
    restored = call('VersionService/RestoreVersion', flowId=flow['id'], version=original,
                    expectedDraftVersion=flow['draftVersion'])['flow']
    rollback = publish(restored)
    assert rollback['nodes'] == before['nodes']
    check_read(rollback, source)
    assert len(calls) == initial_count + 4 and len(set(calls)) == 1
    print(source, '→ 0.4.0 review, publication and read-only rollback passed', flush=True)


def upgrade_only(args):
    """Keep the provider migration isolated from every simulated write and picker grant."""
    raw = args.previous.read_bytes()
    version = json.loads(raw)['manifest']['version']
    if hashlib.sha256(raw).hexdigest() != PREVIOUS.get(version):
        raise ValueError('Unexpected previous Gmail bundle SHA-256')
    legacy = version != '0.3.0'
    if legacy and hashlib.sha256(args.legacy_provider.read_bytes()).hexdigest() != PROVIDER:
        raise ValueError('Expected the published Google provider 0.1.0')
    oauth = consent.OAuth(TOKEN)
    calls = []
    expected = 'previous'

    def respond(method, path, headers, raw):
        if path == '/token':
            return oauth.exchange(method, path, headers, raw)
        assert method == 'GET' and not raw and headers['x-fixture-origin'] == ORIGIN
        assert headers['Authorization'] == 'Bearer access-' + expected
        url = urlsplit(path)
        assert url.path == PATH and parse_qs(url.query) == dict(
            q=[ITEM['search']], maxResults=['1'], pageToken=[ITEM['cursor']],
            labelIds=['INBOX', 'STARRED'] if legacy else ['INBOX'])
        calls.append(path)
        return 200, PAGE

    with tempfile.TemporaryFile() as logs:
        with api.tenant(respond, upgrade=legacy, log=logs, trace=True) as call:
            def check_read(flow, pin):
                nonlocal expected
                expected = 'previous' if pin == previous[2] else 'readonly'
                count = len(calls)
                rows, = run_flow(call, flow, ['read'], stored=True, item=ITEM)
                row, = rows
                assert (row['body'] if '@0.1.0:' in pin else row) == PAGE
                assert len(calls) == count + 1 and calls[-1] == calls[0]

            previous = seed_previous(call, args, oauth, legacy)
            saved = call('FlowService/GetFlow', id=previous[0]['id'])['flow']
            check_read(saved, previous[2])
            print(f'Saved {version} read passed before candidate installation', flush=True)
            if legacy:
                call.upgrade()
                check_read(saved, previous[2])
                print('Pinned read passed after server migration with original consent', flush=True)
            plugin = api.install(call, args.bundle)
            assert sorted(plugin['requestedHosts']) == HOSTS and not plugin.get('providerPin')
            kind, = [k for k in plugin['kinds'] if '.gmail.messages@' in k]
            recipe, = [r['id'] for r in plugin['credentialRequests'] if r['label'] == 'Gmail']
            assert smoke_flow(kind, recipe) == json.loads(Path('smoke.json').read_text())
            check_grant(consent.activate(call, plugin, [recipe], enabled=True, hosts=HOSTS), recipe)
            account = read_account(call, oauth, recipe, 'readonly', access='read')
            upgrade(call, previous, kind, account, calls, check_read)
        logs.seek(0)
        output = logs.read()
        assert output and all(s not in output for s in (
            b'access-previous', b'refresh-previous', b'access-readonly', b'refresh-readonly', b'sentinel'))
        print('Only three approved hosts, read-only OAuth and identical Gmail GETs; no fixture secrets in logs')


def check(args):
    oauth = consent.OAuth(TOKEN)
    calls = []
    mode = 'list'
    expected = 'generic'

    def respond(method, path, headers, raw):
        if path == '/token':
            return oauth.exchange(method, path, headers, raw)
        calls.append((method, path, headers.get('Content-Type'), raw))
        assert headers['x-fixture-origin'] == ORIGIN
        assert headers['Authorization'] == 'Bearer access-' + expected
        if path.startswith('/gmail/v1/users/me/labels?'):
            assert method == 'GET' and expected in ('readonly', 'both')
            return 200, dict(labels=[dict(id='INBOX', name='Inbox', type='system'),
                                     dict(id='Label_12', name='Receipts', type='user')])
        errors = {'missing': 404, 'rejected': 400, 'denied': 403, 'limited': 429, 'outage': 503}
        if mode in errors:
            return errors[mode], {'error': 'access-' + expected}
        if mode == 'invalid':
            return 200, b'not-json'
        if mode == 'uncertain':
            assert method == 'POST' and path == PATH + '/send'
            return None, None
        if mode == 'empty-page':
            return 200, dict(messages=[], resultSizeEstimate=0)
        if mode == 'mixed':
            return 200, [] if len(calls) == 1 else [dict(id=1), 2, None, [3], 2]
        if mode == 'empty-array':
            return 200, []
        if mode == 'limit':
            # The final reply fits on its own but exceeds the execution's item limit.
            return 200, [0] * 100_000 if len(calls) == 16 else PAGE
        if mode == 'collect' and len(calls) == 2:
            return 403, dict(error='access-' + expected)
        if mode == 'redact':
            return 200, dict(reflected='access-' + expected), {'X-Echo': 'access-' + expected}
        if mode in ('boundary', 'oversize'):
            return 200, json.dumps(PAGE).encode().ljust(10*1024*1024 + int(mode == 'oversize'))
        if method == 'POST':
            assert path == PATH + '/send'
            return 200, RECEIPT
        if path.startswith(PATH + '/'):
            return 200, MESSAGE
        return 200, PAGE, {'X-Request-Id': 'fixture'}

    with api.tenant(respond) as call:
        def bearer(origin):
            return call('CredentialService/CreateCredential', name='Bearer '+origin, type='httpBearer',
                        fields=dict(origin=origin, token='access-generic'))['credential']['id']

        generic = bearer(ORIGIN)
        wrong = bearer('https://other.invalid')
        plugin = api.install(call, args.bundle, 'wormation/plugin-gmail' if args.marketplace else None)
        kind, = [k for k in plugin['kinds'] if '.gmail.messages@' in k]
        component = base64.b64decode(json.loads(args.bundle.read_bytes())['component'], validate=True)
        digest = hashlib.sha256(component).hexdigest()
        assert kind == f'tenantpkg.gmail.gmail.messages@0.4.0:{digest}'
        if not args.marketplace and args.bundle == LOCAL_BUNDLE:
            assert component == Path('plugin.wasm').read_bytes()
        target, = [r for r in plugin['credentialRequests'] if r['label'] == 'Gmail']
        assert not plugin.get('providerPin') and sorted(plugin['requestedHosts']) == HOSTS
        print(kind, target['id'], hashlib.sha256(args.bundle.read_bytes()).hexdigest(), flush=True)
        activation = dict(package='gmail', version=plugin['version'], installation=plugin['installation'],
                          enabled=True, hosts=HOSTS, approvedTypes=[target['id']], acknowledgeUnsigned=True)
        activate = 'PluginService/SetPluginActivation'
        call(activate, **activation)
        node_type = next(t for t in call('FlowService/ListNodeTypes')['types'] if t['type'] == kind)
        assert all(f['name'] != 'baseUrl' for f in json.loads(node_type['configSchemaJson'])['fields'])

        def blocked(config, who):
            calls.clear()
            try:
                result = api.run(call, kind, dict(config, credential=who), [ITEM])
            except RuntimeError as err:
                assert 'credential' in str(err).lower() and 'access-' not in str(err)
            else:
                assert result['status'] == 'failed' and 'access-' not in json.dumps(result)
            assert not calls

        assert not calls
        blocked(SEND, generic)
        accounts = {}
        for scope, access in [('readonly', 'read'), ('send', 'send'), ('both', 'both')]:
            saved_account = call('CredentialService/CreateCredential', type=target['id'], name=f'Gmail {scope} smoke account',
                                 fields=dict(client_id='fixture', client_secret='sentinel', access=access))['credential']
            assert saved_account['oauthStatus'] == 'CREDENTIAL_O_AUTH_STATUS_NOT_AUTHORIZED'
            account = saved_account['id']
            if access == 'both':
                pair = SCOPE+'readonly '+SCOPE+'send'
                oauth.authorize(call, account, scope, AUTH, pair, granted=SCOPE+'readonly')
                oauth.authorize(call, account, scope, AUTH, pair, granted=SCOPE+'send '+SCOPE+'readonly')
            else:
                oauth.authorize(call, account, scope, AUTH, SCOPE+scope)
            accounts[scope] = account
        assert not calls
        blocked(SEND, accounts['readonly'])
        blocked(LIST, accounts['send'])
        blocked(LIST, generic)
        smoke = smoke_flow(kind, target['id'])
        if not args.export_smoke:
            assert json.loads(Path('smoke.json').read_text()) == smoke
        flow_id, = call('VersionService/ImportBundle', bundleJson=json.dumps(smoke))['flowIds']
        saved = call('FlowService/GetFlow', id=flow_id)['flow']
        node, = [n for n in saved['nodes'] if n['type'] == kind]
        assert json.loads(node['configJson'])['credential'] == accounts['readonly']
        lookup = dict(kind=kind, field='labelId', flowId=flow_id, search='cei')
        call(activate, **dict(activation, operations=[dict(kind=kind, operation='choices:labelId', approved=True)]))
        for expected in ('readonly', 'both'):
            page = call('PluginService/LookupPluginChoices', **lookup, credentialId=accounts[expected])
            assert page['choices'] == [dict(label='Receipts', value='Label_12', detail='user')]
        calls.clear()
        try:
            call('PluginService/LookupPluginChoices', **lookup, credentialId=accounts['send'])
        except RuntimeError as err:
            assert 'read access' in str(err), err
        else:
            raise AssertionError('Send-only credential listed labels')
        assert not calls
        inventory = call('CredentialService/ListCredentials')['credentials']
        assert {c['id'] for c in inventory if c.get('oauthStatus') == 'CREDENTIAL_O_AUTH_STATUS_AUTHORIZED'} >= set(accounts.values())
        oauth.authorize(call, accounts['readonly'], 'expired', AUTH, SCOPE+'readonly', expires=1)
        oauth.revoked.add('refresh-expired')
        try:
            call('PluginService/LookupPluginChoices', **lookup, credentialId=accounts['readonly'])
        except RuntimeError as err:
            assert 'reconnect' in str(err).lower() and 'refresh-expired' not in str(err), err
        else:
            raise AssertionError('Revoked refresh token allowed label lookup')
        assert not calls and 'refresh-expired' in oauth.refreshes
        expected = 'readonly'
        oauth.authorize(call, accounts['readonly'], expected, AUTH, SCOPE+'readonly')
        assert call('PluginService/LookupPluginChoices', **lookup, credentialId=accounts[expected])['choices']
        calls.clear()
        expected = 'send'
        composed = dict(operation='send', sendMode='compose', to='a@example.org', subject='Résumé',
                        text='{{ $json.search }}', credential=accounts['send'])
        result = api.run(call, kind, composed, [ITEM])
        assert result['status'] == 'succeeded' and len(calls) == 1, result.get('error')
        mime = base64.urlsafe_b64decode(json.loads(calls[0][3])['raw'] + '===')
        assert mime.startswith(b'To: a@example.org\r\nSubject: =?UTF-8?B?')
        assert base64.b64decode(mime.split(b'\r\n\r\n')[1]).decode() == ITEM['search']
        calls.clear()
        expected = 'readonly'
        named = dict(search='{{ $json.search }}', labelId='Label_12', maxResults='5',
                     combineMessages=False, credential=accounts['readonly'])
        result = api.run(call, kind, dict(named, baseUrl=ORIGIN), [ITEM, ITEM])
        assert json.loads(result['itemsJson']) == PAGE['messages'] * 2 and len(calls) == 2
        assert parse_qs(urlsplit(calls[0][1]).query) == dict(q=[ITEM['search']], labelIds=['Label_12'], maxResults=['5'])
        mode = 'empty-page'
        assert json.loads(api.run(call, kind, named, [ITEM])['itemsJson']) == []
        mode = 'list'
        print('Label search, send-only denial, OAuth status, composed mail and message rows passed', flush=True)
        check_draft(call, saved, calls, kind, accounts['readonly'])
        mode = 'empty-array'
        calls.clear()
        saved = call('FlowService/GetFlow', id=flow_id)['flow']
        read = next(n for n in saved['nodes'] if n['id'] == 'read')
        read['configJson'] = json.dumps(dict(operation='list', credential=accounts['readonly']))
        assert run_flow(call, saved, ['read']) == [[]] and len(calls) == 1
        def compare(config, count, ok, scope):
            nonlocal expected
            observed = []
            inputs = [ITEM] * (16 if mode == 'batch' else 1)
            if mode == 'send':
                inputs.append(dict(ITEM, payload=dict(raw='_-A=', threadId='t2')))
            for node, who, expected, settings in [
                (kind, accounts.get(scope, generic), scope, dict(config, useRawData=True)),
                (kind, accounts.get(scope, generic), scope, config),
            ]:
                calls.clear()
                result = api.run(call, node, dict(settings, credential=who), inputs)
                assert 'access-' not in json.dumps(result) and 'sentinel' not in json.dumps(result)
                assert len(calls) == count and result['status'] == ('succeeded' if ok else 'failed'), (
                    mode, node, len(calls), result.get('error'))
                rows = json.loads(result.get('itemsJson') or '[]')
                if settings.get('useRawData'):
                    for row in rows:
                        row['headers'].pop('date', None)
                observed.append((calls.copy(), rows))
            full, direct = observed
            assert full[0] == direct[0], mode
            body = {'send': RECEIPT, 'default': RECEIPT, 'get': MESSAGE, 'encoded': MESSAGE,
                    'empty-page': dict(messages=[], resultSizeEstimate=0)}.get(mode, PAGE)
            assert direct[1] == ([body] * len(inputs) if ok else []), mode
            if mode == 'send':
                assert [json.loads(c[3]) for c in calls] == [i['payload'] for i in inputs]
            if mode == 'list':
                assert 'labelIds=INBOX&labelIds=STARRED&pageToken=next%2B%2F%3D' in calls[0][1]
            if mode == 'get':
                assert calls[0][1] == PATH + '/' + ITEM['id']
            if mode == 'encoded':
                assert calls[0][1] == PATH + '/a%2Fb%20%25%3F%23'
            print(mode, scope, count, 'requests per run', flush=True)

        for mode, config in [('list', LIST), ('get', GET), ('send', SEND), ('empty-page', LIST)]:
            compare(config, 2 if config == SEND else 1, True, 'send' if config == SEND else 'readonly')
            compare(config, 2 if config == SEND else 1, True, 'both')
        activation['operations'] = [dict(kind=kind, operation='http-alternative', approved=True)]
        call(activate, **activation)
        blocked(LIST, wrong)
        blocked(SEND, accounts['readonly'])
        for mode, config, count, ok in [
            ('list', LIST, 1, True), ('get', GET, 1, True), ('send', SEND, 2, True),
            ('encoded', dict(GET, message='a/b %?#'), 1, True),
            ('default', dict(operation='send'), 0, False), ('empty', dict(GET, message=''), 0, False),
            ('dot', dict(GET, message='..'), 0, False), ('malformed', dict(SEND, body='{'), 0, False),
            ('missing', GET, 1, False), ('rejected', SEND, 1, False), ('denied', LIST, 1, False),
            ('limited', SEND, 1, False), ('outage', SEND, 1, False),
            ('invalid', LIST, 1, False), ('boundary', LIST, 1, True), ('oversize', LIST, 1, False),
            ('batch', LIST, 16, True),
        ]:
            compare(config, count, ok, 'generic')
        for full in (False, True):
            expected = 'readonly'
            config = dict(operation='list', credential=accounts['readonly'], useRawData=full)
            mode = 'mixed'
            calls.clear()
            result = api.run(call, kind, config, [ITEM, ITEM])
            assert len(calls) == 2 and result['status'] == 'succeeded'
            rows = json.loads(result['itemsJson'])
            if full:
                assert [r['body'] for r in rows] == [[], [dict(id=1), 2, None, [3], 2]]
            else:
                assert rows == [dict(id=1), dict(value=2), dict(value=None), dict(value=[3]), dict(value=2)]
            mode = 'redact'
            calls.clear()
            result = api.run(call, kind, config, [ITEM])
            assert len(calls) == 1 and result['status'] == 'succeeded' and 'access-' not in json.dumps(result)
            expected = 'send'
            config = dict(SEND, credential=accounts['send'], useRawData=full)
            mode = 'collect'
            for collect in (False, True):
                calls.clear()
                result = api.run(call, kind, config, [ITEM]*3, collect=collect)
                assert 'access-' not in json.dumps(result)
                if collect:
                    assert len(calls) == 3 and len(json.loads(result['itemsJson'])) == 2
                    failure, = result['failures']
                    assert 'item 1:' in failure['error'] and '403' in failure['error']
                else:
                    assert len(calls) == 2 and result['status'] == 'failed'
            mode = 'uncertain'
            calls.clear()
            result = api.run(call, kind, config, [ITEM, ITEM])
            assert len(calls) == 1 and result['status'] == 'failed'
            assert json.loads(calls[0][3]) == ITEM['payload'] and 'access-' not in json.dumps(result)
        print('Both modes: mixed lists, redaction, stop/collect and lost Send acknowledgement passed', flush=True)
        expected = 'readonly'
        mode = 'limit'
        calls.clear()
        result = api.run(call, kind, dict(credential=accounts['readonly']), [ITEM]*17)
        assert result['status'] == 'failed' and len(calls) == 16, (len(calls), result.get('error'))
        assert '100,000' in json.dumps(result), result.get('error')
        print('Cross-window item limit stopped before request 17', flush=True)
        mode = 'send'
        calls.clear()
        def withdraw():
            return call(activate, **dict(activation, operations=[
                dict(kind=kind, operation='http-alternative', approved=False)]))

        result = api.resume_snapshot(call, kind, dict(SEND, credential=generic), [ITEM], before_resume=withdraw)
        assert result['status'] == 'failed' and not calls
        call(activate, **activation)
        # HTTP alternative remains approved while Google refuses this account's refresh.
        oauth.authorize(call, accounts['readonly'], 'revoked', AUTH, SCOPE+'readonly', expires=1)
        oauth.revoked.add('refresh-revoked')
        for full in (False, True):
            blocked(dict(LIST, useRawData=full), accounts['readonly'])
        assert oauth.refreshes[-1] == 'refresh-revoked'
        result = api.resume_snapshot(call, kind, dict(SEND, credential=accounts['send']), [ITEM],
                                     before_resume=lambda: call(activate, **dict(activation, approvedTypes=[])))
        assert result['status'] == 'failed' and not calls
        second = call('TeamService/CreateTenant', name='Second', slug='second')['tenantId']
        call('TeamService/SwitchTenant', tenantId=second)
        assert not call('PluginService/ListPlugins').get('plugins')
        try:
            api.run(call, kind, dict(SEND, credential=generic), [ITEM])
        except RuntimeError as err:
            assert 'access-' not in str(err)
        else:
            raise AssertionError('foreign Gmail node admitted')
        assert not calls
        if args.export_smoke:
            args.export_smoke.write_text(json.dumps(smoke, ensure_ascii=False, indent=2)+'\n')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wormation", type=Path, default=Path("../../wormation"))
    parser.add_argument("--bundle", type=Path, default=LOCAL_BUNDLE)
    parser.add_argument("--legacy-provider", type=Path, default=Path("../credential-provider-google/google.wormation-plugin"))
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--previous", type=Path, help="Separate read-only upgrade from 0.3.0 (local) or 0.2.0/0.1.0 (published)")
    parser.add_argument("--upgrade-only", action="store_true", help="Run only the isolated --previous check")
    parser.add_argument("--export-smoke",type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration as api
    import consent
    if args.upgrade_only and (not args.previous or args.export_smoke or args.marketplace):
        parser.error("--upgrade-only requires --previous and local files without --export-smoke or --marketplace")
    if args.previous:
        upgrade_only(args)
    if not args.upgrade_only:
        check(args)
