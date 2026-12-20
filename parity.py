"""Compare installed Gmail with integration.gmail using only loopback transport."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys

ORIGIN = 'https://gmail.googleapis.com'
AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN = 'https://oauth2.googleapis.com'
HOSTS = ['accounts.google.com', 'gmail.googleapis.com', 'oauth2.googleapis.com']
SCOPE = 'https://www.googleapis.com/auth/gmail.'
NATIVE = 'integration.gmail'
PATH = '/gmail/v1/users/me/messages'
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
OLD_DIGEST = 'ff3345cea1a6c064513aa606f3a0caa847c85cea5cd6febf198d3a70bfa08b9c'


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


def run_draft(call, flow, nodes):
    run = call('RunService/StartRun', flowId=flow['id'], draft=flow, inputJson='[{}]')['runId']
    call('RunService/WatchRun', runId=run)
    state = call('RunService/GetRun', runId=run)['state']['run']
    assert state['status'] == 'succeeded', state.get('error')
    return [json.loads(call('RunService/GetNodeData', runId=run, nodeId=node,
                            side='DATA_SIDE_OUTPUT')['itemsJson']) for node in nodes]


def check_draft(call, saved, calls, kind, account):
    # Execute the actual imported smoke flow, then extend the draft with two readers.
    calls.clear()
    assert run_draft(call, saved, ['read']) == [[PAGE]]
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
        page, message, more = run_draft(call, saved, ['read', 'get', 'more'])
        assert len(page) == 1 and (page[0]['body'] if full else page[0]) == PAGE
        assert message == [MESSAGE] and more == [PAGE]
        assert calls[0][1] == PATH + '?maxResults=1'
        assert sorted(c[1] for c in calls[1:]) == [PATH + '/m1', PATH + '?pageToken=again%2B%2F%3D']
    print('Imported read smoke and reopened List → Get / next page drafts passed', flush=True)


def upgrade(call, previous, kind, account, calls):
    """Review a pinned read draft, apply its patch and restore the old publication."""
    assert hashlib.sha256(previous.read_bytes()).hexdigest() == OLD_DIGEST
    old = api.install(call, previous)
    source, = old['kinds']
    consent.link(call, old, account, hosts=HOSTS)
    flow = call('FlowService/CreateFlow', name='Gmail read upgrade')['flow']
    start, = flow['nodes']
    config = dict(operation='list', credential=account)
    flow['nodes'].append(dict(id='read', type=source, configJson=json.dumps(config)))
    flow['edges'] = [{'from': start['id'], 'to': 'read'}]

    def save():
        return call('FlowService/SaveFlow', flow=flow, expectedDraftVersion=flow['draftVersion'])['flow']

    def publish(draft):
        return call('VersionService/PublishFlow', flowId=flow['id'], expectedDraftVersion=draft['draftVersion'],
                    expectedPublishedVersion=draft.get('publishedVersion', '0'))['flow']

    flow = publish(save())
    original = flow['publishedVersion']
    calls.clear()
    assert run_draft(call, flow, ['read'])[0][0]['body'] == PAGE
    review = call('FlowService/ReviewPluginUpgrade', flow=flow,
                  selection=[dict(nodeId='read', source=source, target=kind)])
    assert len(calls) == 1 and review.get('patch'), review.get('diagnostics')
    patch, = review['patch']
    assert patch['target'] == kind and json.loads(patch['configJson']) == config
    next(n for n in flow['nodes'] if n['id'] == 'read').update(type=kind, configJson=patch['configJson'])
    flow = save()
    assert flow['publishedVersion'] == original and run_draft(call, flow, ['read']) == [[PAGE]]
    flow = publish(flow)
    restored = call('VersionService/RestoreVersion', flowId=flow['id'], version=original,
                    expectedDraftVersion=flow['draftVersion'])['flow']
    rollback = publish(restored)
    assert next(n for n in rollback['nodes'] if n['id'] == 'read')['type'] == source
    assert run_draft(call, rollback, ['read'])[0][0]['body'] == PAGE
    assert len(calls) == 3 and all(c[0] == 'GET' for c in calls)
    print('0.1.0 → 0.2.0 review, publication and read-only rollback passed', flush=True)
    return old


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
        if mode in ('missing', 'rejected', 'denied'):
            return {'missing': 404, 'rejected': 400, 'denied': 403}[mode], {'error': 'access-' + expected}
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
        assert api.native_resume(call, NATIVE, dict(LIST, credential=generic), [ITEM])[0]['body'] == PAGE
        calls.clear()
        provider = api.install(call, args.provider, 'wormation/credential-provider-google' if args.marketplace else None)

        def recipes(package):
            return {scope: next(r['id'] for r in package['credentialRequests'] if SCOPE+scope in r['strategy'])
                    for scope in ('readonly', 'send')}

        types = recipes(provider)
        consent.activate(call, provider, list(types.values()), hosts=HOSTS)
        accounts = {}
        for scope, recipe in types.items():
            account = call('CredentialService/CreateCredential', type=recipe, name=f'Gmail {scope} smoke account',
                           fields=dict(client_id='fixture', client_secret='sentinel'))['credential']['id']
            oauth.authorize(call, account, scope, AUTH, SCOPE+scope)
            accounts[scope] = account
        plugin = api.install(call, args.bundle, 'wormation/plugin-gmail' if args.marketplace else None)
        kind, = plugin['kinds']
        component = base64.b64decode(json.loads(args.bundle.read_bytes())['component'], validate=True)
        digest = hashlib.sha256(component).hexdigest()
        assert kind == f'tenantpkg.gmail.gmail.messages@0.2.0:{digest}'
        if not args.marketplace:
            assert component == Path('plugin.wasm').read_bytes()
        targets = recipes(plugin)
        assert plugin['providerPin'] == provider['providerPin'] and len(plugin['credentialRequests']) == 2
        print(kind, targets, types, hashlib.sha256(args.bundle.read_bytes()).hexdigest(), flush=True)
        activation = dict(package='gmail', version=plugin['version'], installation=plugin['installation'],
                          enabled=True, hosts=HOSTS, approvedTypes=list(targets.values()), acknowledgeUnsigned=True)
        activate = 'PluginService/SetPluginActivation'
        call(activate, **activation)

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
        blocked(SEND, accounts['send'])
        candidates = call('PluginService/ListPluginCredentials', package='gmail', version=plugin['version'])['candidates']
        links = []
        for scope, account in accounts.items():
            row, = [c for c in candidates if c['id'] == account]
            assert not row.get('reason') and not row.get('linked') and row['targetType'] == targets[scope]
            links.append(dict(id=account, targetType=targets[scope], revision=row['revision'], grant=True))
        call(activate, **activation, changes=links)
        assert not calls
        blocked(SEND, accounts['readonly'])
        blocked(LIST, accounts['send'])
        blocked(LIST, generic)
        smoke = smoke_flow(kind, types['readonly'])
        if not args.export_smoke:
            assert json.loads(Path('smoke.json').read_text()) == smoke
        flow_id, = call('VersionService/ImportBundle', bundleJson=json.dumps(smoke))['flowIds']
        saved = call('FlowService/GetFlow', id=flow_id)['flow']
        node, = [n for n in saved['nodes'] if n['type'] == kind]
        assert json.loads(node['configJson'])['credential'] == accounts['readonly']
        expected = 'readonly'
        check_draft(call, saved, calls, kind, accounts['readonly'])
        mode = 'empty-array'
        calls.clear()
        saved = call('FlowService/GetFlow', id=flow_id)['flow']
        read = next(n for n in saved['nodes'] if n['id'] == 'read')
        read['configJson'] = json.dumps(dict(operation='list', credential=accounts['readonly']))
        assert run_draft(call, saved, ['read']) == [[]] and len(calls) == 1
        if args.previous:
            mode = 'list'
            old = upgrade(call, args.previous, kind, accounts['readonly'], calls)
            if args.migration:
                # The native replacement catalog still targets the 0.1.0 release.
                source, = old['kinds']
                legacy = dict(activation, version=old['version'], installation=old['installation'],
                              approvedTypes=list(recipes(old).values()),
                              operations=[dict(kind=source, operation='http-alternative', approved=True)])
                row, = [c for c in call('PluginService/ListPluginCredentials', package='gmail',
                                       version=old['version'])['candidates'] if c['id'] == accounts['send']]
                calls.clear()
                call(activate, **legacy, changes=[dict(id=row['id'], targetType=row['targetType'],
                                                       revision=row['revision'], grant=True)])
                provider_only = dict(legacy, operations=[])
                for config in (LIST, GET, SEND):
                    api.migration(call, [(NATIVE, generic), (source, generic)], config, legacy)
                    selected = accounts['send' if config == SEND else 'readonly']
                    call(activate, **provider_only)
                    api.migration(call, [(NATIVE, generic), (source, selected)], config, provider_only)
                    call(activate, **legacy)
                assert not calls

        def compare(config, count, ok, scope):
            nonlocal expected
            observed = []
            inputs = [ITEM] * (16 if mode == 'batch' else 1)
            if mode == 'send':
                inputs.append(dict(ITEM, payload=dict(raw='_-A=', threadId='t2')))
            for node, who, expected, settings in [
                (NATIVE, generic, 'generic', config),
                (kind, accounts.get(scope, generic), scope, dict(config, useRawData=True)),
                (kind, accounts.get(scope, generic), scope, config),
            ]:
                calls.clear()
                result = api.run(call, node, dict(settings, credential=who), inputs)
                assert 'access-' not in json.dumps(result) and 'sentinel' not in json.dumps(result)
                assert len(calls) == count and result['status'] == ('succeeded' if ok else 'failed'), (
                    mode, node, len(calls), result.get('error'))
                rows = json.loads(result.get('itemsJson') or '[]')
                if node == NATIVE or settings.get('useRawData'):
                    for row in rows:
                        row['headers'].pop('date', None)
                observed.append((calls.copy(), rows))
            native, full, direct = observed
            assert native == full and native[0] == direct[0], mode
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
            print(mode, scope, count, 'requests per implementation', flush=True)

        for mode, config in [('list', LIST), ('get', GET), ('send', SEND), ('empty-page', LIST)]:
            compare(config, 2 if config == SEND else 1, True, 'send' if config == SEND else 'readonly')
        activation['operations'] = [dict(kind=kind, operation='http-alternative', approved=True)]
        call(activate, **activation)
        blocked(LIST, wrong)
        blocked(SEND, accounts['readonly'])
        for mode, config, count, ok in [
            ('list', LIST, 1, True), ('get', GET, 1, True), ('send', SEND, 2, True),
            ('encoded', dict(GET, message='a/b %?#'), 1, True),
            ('default', dict(operation='send'), 1, True), ('empty', dict(GET, message=''), 0, False),
            ('dot', dict(GET, message='..'), 0, False), ('malformed', dict(SEND, body='{'), 0, False),
            ('missing', GET, 1, False), ('rejected', SEND, 1, False), ('denied', LIST, 1, False),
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
                                     before_resume=lambda: consent.activate(call, provider, [], hosts=HOSTS))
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
    parser.add_argument("--bundle", type=Path, default=Path("target/gmail.wormation-plugin"))
    parser.add_argument("--provider", type=Path, default=Path("../credential-provider-google/google.wormation-plugin"))
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--previous", type=Path, help="released Gmail 0.1.0 bundle for upgrade and rollback")
    parser.add_argument("--migration", action="store_true", help="also check the old native replacement catalog")
    parser.add_argument("--export-smoke",type=Path)
    args = parser.parse_args()
    if args.migration and not args.previous:
        parser.error("--migration requires --previous with the catalog's pinned Gmail 0.1.0 release")
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration as api
    import consent
    check(args)
