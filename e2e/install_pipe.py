"""Install (or update) pipe/ui_parity_pipe.py as the Function "ui_parity" on an Open WebUI, and turn it on.

Usage: python e2e/install_pipe.py BASE_URL ADMIN_EMAIL ADMIN_PASSWORD
"""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

base, email, password = sys.argv[1:4]


def call(method, path, body=None, token=None):
    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={'Content-Type': 'application/json', **({'Authorization': f'Bearer {token}'} if token else {})},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read() or b'null')


token = call('POST', '/api/v1/auths/signin', {'email': email, 'password': password})['token']
form = {
    'id': 'ui_parity',
    'name': 'UI parity runs',
    'meta': {'description': 'Answer API requests the way the chat UI would.'},
    'content': (Path(__file__).parent.parent / 'pipe' / 'ui_parity_pipe.py').read_text(),
}
try:
    call('POST', '/api/v1/functions/create', form, token)
except urllib.error.HTTPError as e:
    if e.code != 400:
        raise
    call('POST', '/api/v1/functions/id/ui_parity/update', form, token)
function = call('GET', '/api/v1/functions/id/ui_parity', token=token)
if not function.get('is_active'):
    call('POST', '/api/v1/functions/id/ui_parity/toggle', token=token)
models = [m['id'] for m in call('GET', '/api/models', token=token)['data'] if m['id'].startswith('ui_parity.')]
print(f'ui_parity installed and active; {len(models)} models, e.g. {models[:3]}')
