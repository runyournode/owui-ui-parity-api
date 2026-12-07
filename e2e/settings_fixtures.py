"""Fixtures for the filter, folder and settings cases of e2e/kb_matrix.py. Idempotent. Run after e2e/kb_fixtures.py.

- filters parity_probe_content / parity_probe_output: inlet makes the model answer INLET-OK; outlet appends
  OUTLET-OK to the reply's content only, or to its output too;
- models probe-content / probe-output (one filter each, no knowledge, no tools);
- a folder "Projet Orion" (admin) holding orion.txt, as a project folder in the UI;
- a memory for runner: "Ma couleur préférée est le turquoise."

Usage: python e2e/settings_fixtures.py BASE_URL ADMIN_EMAIL ADMIN_PASSWORD BASE_MODEL KB_JSON
"""

import json
import sys
from pathlib import Path

import httpx

base, email, password, base_model, kb_json = sys.argv[1:6]
ids = json.loads(Path(kb_json).read_text())
EVERYONE = [{'principal_type': 'user', 'principal_id': '*', 'permission': 'read'}]
http = httpx.Client(base_url=base, timeout=120)


def token(e, p):
    return http.post('/api/v1/auths/signin', json={'email': e, 'password': p}).raise_for_status().json()['token']


ADMIN, RUNNER = token(email, password), token('runner@localhost', 'runner')


def call(method, path, tok=ADMIN, **kwargs):
    r = http.request(method, path, headers={'Authorization': f'Bearer {tok}'}, **kwargs)
    if r.status_code >= 400:
        raise RuntimeError(f'{method} {path}: {r.status_code} {r.text[:300]}')
    return r.json() if r.content else None


PROBE = '''"""
title: Parity probe ({mode})
"""
from pydantic import BaseModel


class Filter:
    class Valves(BaseModel):
        pass

    def __init__(self):
        self.valves = self.Valves()

    def inlet(self, body: dict, __user__: dict | None = None) -> dict:
        for message in reversed(body.get("messages", [])):
            if message.get("role") == "user":
                message["content"] = "Réponds exactement et uniquement par : INLET-OK"
                break
        return body

    def outlet(self, body: dict, __user__: dict | None = None) -> dict:
        message = body["messages"][-1]
        message["content"] = (message.get("content") or "") + "\\n\\nOUTLET-OK"
        if "{mode}" == "output":
            for item in reversed(message.get("output") or []):
                if item.get("type") == "message" and item.get("content"):
                    item["content"][-1]["text"] = item["content"][-1].get("text", "") + "\\n\\nOUTLET-OK"
                    break
        return body
'''
existing = {f['id'] for f in call('GET', '/api/v1/functions/')}
for mode in ('content', 'output'):
    fid = f'parity_probe_{mode}'
    form = {
        'id': fid,
        'name': f'Parity probe {mode}',
        'content': PROBE.replace('{mode}', mode),
        'meta': {'description': 'Deterministic inlet/outlet probe'},
    }
    if fid in existing:
        call('POST', f'/api/v1/functions/id/{fid}/update', json=form)
    else:
        call('POST', '/api/v1/functions/create', json=form)
    if not call('GET', f'/api/v1/functions/id/{fid}')['is_active']:
        call('POST', f'/api/v1/functions/id/{fid}/toggle')
    model = {
        'id': f'probe-{mode}',
        'name': f'probe-{mode}',
        'base_model_id': base_model,
        'params': {'function_calling': 'native', 'max_tokens': 2000},
        'meta': {'filterIds': [fid], 'toolIds': []},
        'access_grants': EVERYONE,
    }
    try:
        call('POST', '/api/v1/models/create', json=model)
    except RuntimeError:
        call('POST', f'/api/v1/models/model/update?id=probe-{mode}', json=model)

folders = call('GET', '/api/v1/folders/')
folder = next((f for f in folders if f['name'] == 'Projet Orion' and not f.get('parent_id')), None)
if folder is None:
    folder = call('POST', '/api/v1/folders/', json={'name': 'Projet Orion'})
orion = call('GET', f'/api/v1/files/{ids["orion_file"]}')
call(
    'POST',
    f'/api/v1/folders/{folder["id"]}/update',
    json={'data': {'files': [{'type': 'file', 'id': orion['id'], 'name': orion['filename'], 'file': orion}]}},
)

memories = call('GET', '/api/v1/memories/', tok=RUNNER) or []
if not any('turquoise' in (m.get('content') or '') for m in memories):
    call('POST', '/api/v1/memories/add', tok=RUNNER, json={'content': 'Ma couleur préférée est le turquoise.'})
call('GET', '/api/models')

ids['orion_folder'] = folder['id']
Path(kb_json).write_text(json.dumps(ids, indent=2))
print('settings fixtures ready: probe-content, probe-output, folder', folder['id'], ', runner memory')
