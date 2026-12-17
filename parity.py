"""Compare installed Gmail with integration.gmail using only loopback transport."""
import argparse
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
        if mode in ('boundary', 'oversize'):
            return 200, json.dumps(PAGE).encode().ljust(10*1024*1024 + int(mode == 'oversize'))
        if method == 'POST':
            assert path == PATH + '/send'
            return 200, dict(id='sent', threadId='t1')
        if path.startswith(PATH + '/'):
            return 200, dict(id='m1', snippet='hello')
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
        if args.marketplace:
            assert json.loads(Path('smoke.json').read_text()) == smoke
        flow_id, = call('VersionService/ImportBundle', bundleJson=json.dumps(smoke))['flowIds']
        saved = call('FlowService/GetFlow', id=flow_id)['flow']
        node, = [n for n in saved['nodes'] if n['type'] == kind]
        assert json.loads(node['configJson'])['credential'] == accounts['readonly']

        def compare(config, count, ok, scope):
            nonlocal expected
            pair = []
            for node, who, expected in [(NATIVE, generic, 'generic'), (kind, accounts.get(scope, generic), scope)]:
                calls.clear()
                result = api.run(call, node, dict(config, credential=who), [ITEM]*(16 if mode == 'batch' else 1))
                assert 'access-' not in json.dumps(result) and 'sentinel' not in json.dumps(result)
                assert len(calls) == count and result['status'] == ('succeeded' if ok else 'failed'), (
                    mode, node, len(calls), result.get('error'))
                rows = json.loads(result.get('itemsJson') or '[]')
                for row in rows:
                    row['headers'].pop('date', None)
                pair.append((calls.copy(), rows))
            assert pair[0] == pair[1], mode
            if mode == 'send':
                assert json.loads(calls[0][3]) == ITEM['payload']
            if mode == 'list':
                assert 'labelIds=INBOX&labelIds=STARRED&pageToken=next%2B%2F%3D' in calls[0][1]
            if mode == 'get':
                assert calls[0][1] == PATH + '/' + ITEM['id']
            if mode == 'encoded':
                assert calls[0][1] == PATH + '/a%2Fb%20%25%3F%23'
            print(mode, scope, count, 'requests per implementation', flush=True)

        for mode, config in [('list', LIST), ('get', GET), ('send', SEND)]:
            compare(config, 1, True, 'send' if config == SEND else 'readonly')
        activation['operations'] = [dict(kind=kind, operation='http-alternative', approved=True)]
        call(activate, **activation)
        blocked(LIST, wrong)
        blocked(SEND, accounts['readonly'])
        for mode, config, count, ok in [
            ('list', LIST, 1, True), ('get', GET, 1, True), ('send', SEND, 1, True),
            ('encoded', dict(GET, message='a/b %?#'), 1, True),
            ('default', dict(operation='send'), 1, True), ('empty', dict(GET, message=''), 0, False),
            ('dot', dict(GET, message='..'), 0, False), ('malformed', dict(SEND, body='{'), 0, False),
            ('missing', GET, 1, False), ('rejected', SEND, 1, False), ('denied', LIST, 1, False),
            ('invalid', LIST, 1, False), ('boundary', LIST, 1, True), ('oversize', LIST, 1, False),
            ('batch', LIST, 16, True),
        ]:
            compare(config, count, ok, 'generic')
        calls.clear()
        def withdraw():
            return call(activate, **dict(activation, operations=[
                dict(kind=kind, operation='http-alternative', approved=False)]))

        result = api.resume_snapshot(call, kind, dict(SEND, credential=generic), [ITEM], before_resume=withdraw)
        assert result['status'] == 'failed' and not calls
        call(activate, **activation)
        if args.migration:
            # The shared helper withdraws provider types; HTTP instead needs grant revocation.
            def migration_call(method, **params):
                if method == activate and not params['approvedTypes']:
                    return withdraw()
                return call(method, **params)

            migration_call.url = call.url
            for config in (LIST, GET, SEND):
                api.migration(migration_call, [(NATIVE, generic), (kind, generic)], config, activation)
            assert not calls
            api.check_second_version(call, args.bundle, dict(activation, operations=[]), flow_id)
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
    parser.add_argument("--provider", type=Path, default=Path("../credential-provider-google/target/release-0.1.0/google-0.1.0.wormation-plugin"))
    parser.add_argument("--marketplace", action="store_true")
    parser.add_argument("--migration", action="store_true")
    parser.add_argument("--export-smoke",type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.wormation.resolve() / "crates/plugin-host/fixtures"))
    import integration as api
    import consent
    check(args)
