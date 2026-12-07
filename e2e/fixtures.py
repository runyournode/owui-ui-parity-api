"""Test fixtures on an Open WebUI, for e2e/check.py and the promptfoo example. Idempotent.

- secret_lookup: a tool created by the admin;
- user_lookup: a tool created by a plain user, shared with everyone;
- a note holding a code, found only through the built-in notes tools;
- parity-test: a workspace model (native function calling) with both tools and, if given, a knowledge base.

Usage: python e2e/fixtures.py BASE_URL ADMIN_EMAIL ADMIN_PASSWORD BASE_MODEL [KNOWLEDGE_ID]
The plain user (runner@localhost / runner) is created if missing.
"""

import json
import sys
import urllib.error
import urllib.request

base, email, password, base_model = sys.argv[1:5]
knowledge_id = sys.argv[5] if len(sys.argv) > 5 else None
EVERYONE = [{'principal_type': 'user', 'principal_id': '*', 'permission': 'read'}]


def call(method, path, body=None, token=None):
    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={'Content-Type': 'application/json', **({'Authorization': f'Bearer {token}'} if token else {})},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read() or b'null')


def tool_source(name: str, title: str, label: str, suffix: str) -> str:
    return f'''"""
title: {title}
"""
class Tools:
    async def {name}(self, word: str) -> str:
        """
        Return the {label} associated with a word. Codes cannot be guessed.
        :param word: the word to look up
        """
        return f"The {label} for {{word!r}} is {{word.upper()}}-{suffix}."
'''


admin = call('POST', '/api/v1/auths/signin', {'email': email, 'password': password})['token']
try:
    call(
        'POST',
        '/api/v1/auths/add',
        {'name': 'Runner', 'email': 'runner@localhost', 'password': 'runner', 'role': 'user'},
        admin,
    )
except urllib.error.HTTPError as e:
    if e.code != 400:
        raise
runner = call('POST', '/api/v1/auths/signin', {'email': 'runner@localhost', 'password': 'runner'})['token']
tools = {t['id'] for t in call('GET', '/api/v1/tools/', token=admin)}

if 'secret_lookup' not in tools:
    call(
        'POST',
        '/api/v1/tools/create',
        {
            'id': 'secret_lookup',
            'name': 'Secret lookup',
            'meta': {'description': 'Admin tool'},
            'access_grants': EVERYONE,
            'content': tool_source('secret_lookup', 'Secret lookup', 'secret code', '7731'),
        },
        admin,
    )
if 'user_lookup' not in tools:
    permissions = call('GET', '/api/v1/users/default/permissions', token=admin)
    call(
        'POST',
        '/api/v1/users/default/permissions',
        {**permissions, 'workspace': {**permissions['workspace'], 'tools': True}},
        admin,
    )
    try:
        call(
            'POST',
            '/api/v1/tools/create',
            {
                'id': 'user_lookup',
                'name': 'User lookup',
                'meta': {'description': 'User tool'},
                'access_grants': EVERYONE,
                'content': tool_source('user_lookup', 'User lookup', 'user code', '4402'),
            },
            runner,
        )
    finally:
        call('POST', '/api/v1/users/default/permissions', permissions, admin)

NOTE = "Le code du coffre-fort de l'atelier est KESTREL-58."
if not any('KESTREL' in json.dumps(n) for n in (call('GET', '/api/v1/notes/', token=admin) or [])):
    call(
        'POST', '/api/v1/notes/create', {'title': "Coffre-fort de l'atelier", 'data': {'content': {'md': NOTE}}}, admin
    )

meta = {'toolIds': ['secret_lookup', 'user_lookup']}
if knowledge_id:
    kb = call('GET', f'/api/v1/knowledge/{knowledge_id}', token=admin)
    meta['knowledge'] = [
        {'id': kb['id'], 'name': kb['name'], 'description': kb.get('description'), 'type': 'collection'}
    ]
form = {
    'id': 'parity-test',
    'name': 'Parity test',
    'base_model_id': base_model,
    'params': {'function_calling': 'native', 'max_tokens': 4000},
    'meta': meta,
    'access_grants': EVERYONE,
}
try:
    call('POST', '/api/v1/models/create', form, admin)
except urllib.error.HTTPError:
    call('POST', '/api/v1/models/model/update?id=parity-test', form, admin)
call('GET', '/api/models', token=admin)
print('fixtures ready: secret_lookup, user_lookup, note, parity-test' + (' (with knowledge)' if knowledge_id else ''))
