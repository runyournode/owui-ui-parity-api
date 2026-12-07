"""Knowledge fixtures for e2e/kb_matrix.py, on top of e2e/fixtures.py. Idempotent.

- KB Lumen (readable by everyone): "Le projet Lumen a pour code d'accès SAPHIR-12."
- KB privée admin (admin only): "Le mot de passe du coffre de la direction est GRENAT-90."
- a file in no knowledge base: "Le projet Orion a pour code ORION-33."
- the filter parity_marker: asks the model to end its answer with FILTRE-OK
- models (native function calling, no tools, readable by everyone):
  kb-one (KB Zéphyrine), kb-two (KB Zéphyrine + KB Lumen), kb-filter (kb-one + the filter),
  kb-full (KB Zéphyrine, whole documents in context: "full context")

Usage: python e2e/kb_fixtures.py BASE_URL ADMIN_EMAIL ADMIN_PASSWORD BASE_MODEL ZEPHYRINE_KB_ID OUT_JSON
"""

import json
import sys
from pathlib import Path

import httpx

base, email, password, base_model, zephyrine_id, out = sys.argv[1:7]
EVERYONE = [{'principal_type': 'user', 'principal_id': '*', 'permission': 'read'}]
http = httpx.Client(base_url=base, timeout=300)
admin = (
    http.post('/api/v1/auths/signin', json={'email': email, 'password': password}).raise_for_status().json()['token']
)
H = {'Authorization': f'Bearer {admin}'}


def call(method, path, **kwargs):
    r = http.request(method, path, headers=H, **kwargs)
    if r.status_code >= 400:
        raise RuntimeError(f'{method} {path}: {r.status_code} {r.text[:300]}')
    return r.json() if r.content else None


def upload(name: str, text: str) -> str:
    r = http.get('/api/v1/files/search', params={'filename': name}, headers=H)
    existing = [f for f in (r.json() if r.status_code == 200 else []) if f['filename'] == name]
    if existing:
        return existing[0]['id']
    f = call(
        'POST',
        '/api/v1/files/',
        params={'process_in_background': 'false'},
        files={'file': (name, text.encode(), 'text/plain')},
    )
    status = call('GET', f'/api/v1/files/{f["id"]}/process/status')
    assert status.get('status') == 'completed', status
    return f['id']


def knowledge(name: str, file_id: str, grants: list) -> str:
    items = call('GET', '/api/v1/knowledge/')
    items = items.get('items', items) if isinstance(items, dict) else items
    kb = next((k for k in items if k['name'] == name), None)
    if kb is None:
        kb = call('POST', '/api/v1/knowledge/create', json={'name': name, 'description': name, 'access_grants': grants})
        call('POST', f'/api/v1/knowledge/{kb["id"]}/file/add', json={'file_id': file_id})
    return kb['id']


def kb_entry(kb_id: str) -> dict:
    kb = call('GET', f'/api/v1/knowledge/{kb_id}')
    return {'id': kb['id'], 'name': kb['name'], 'description': kb.get('description'), 'type': 'collection'}


def model(model_id: str, knowledge_ids: list, params: dict | None = None, **meta):
    form = {
        'id': model_id,
        'name': model_id,
        'base_model_id': base_model,
        'params': {'function_calling': 'native', 'max_tokens': 4000, **(params or {})},
        'meta': {'knowledge': [kb_entry(k) for k in knowledge_ids], **meta},
        'access_grants': EVERYONE,
    }
    try:
        call('POST', '/api/v1/models/create', json=form)
    except RuntimeError:
        call('POST', f'/api/v1/models/model/update?id={model_id}', json=form)


lumen_file = upload(
    'lumen.txt', "Fiche projet Lumen.\nLe projet Lumen a pour code d'accès SAPHIR-12.\nResponsable : Odile Marchetti."
)
private_file = upload(
    'coffre-direction.txt', 'Note confidentielle.\nLe mot de passe du coffre de la direction est GRENAT-90.'
)
orion_file = upload('orion.txt', 'Fiche projet Orion.\nLe projet Orion a pour code ORION-33.')
lumen = knowledge('KB Lumen', lumen_file, EVERYONE)
private = knowledge('KB privée admin', private_file, [])

FILTER = '''"""
title: Parity marker
"""
from pydantic import BaseModel


class Filter:
    class Valves(BaseModel):
        pass

    def __init__(self):
        self.valves = self.Valves()

    def inlet(self, body: dict, __user__: dict | None = None) -> dict:
        body["messages"] = [
            {"role": "system", "content": "Termine toujours ta réponse par le mot FILTRE-OK."},
            *body.get("messages", []),
        ]
        return body
'''
if not any(f['id'] == 'parity_marker' for f in call('GET', '/api/v1/functions/')):
    call(
        'POST',
        '/api/v1/functions/create',
        json={
            'id': 'parity_marker',
            'name': 'Parity marker',
            'content': FILTER,
            'meta': {'description': 'Adds a marker to answers'},
        },
    )
if not call('GET', '/api/v1/functions/id/parity_marker')['is_active']:
    call('POST', '/api/v1/functions/id/parity_marker/toggle')

model('kb-one', [zephyrine_id])
model('kb-two', [zephyrine_id, lumen])
model('kb-filter', [zephyrine_id], filterIds=['parity_marker'])
model('kb-full', [zephyrine_id], params={'function_calling': 'native'})
# Full context for kb-full: the knowledge entry carries the flag the UI sets.
full = call('GET', '/api/v1/models/model?id=kb-full')
full['meta']['knowledge'] = [{**k, 'context': 'full'} for k in full['meta']['knowledge']]
call('POST', '/api/v1/models/model/update?id=kb-full', json={**full, 'access_grants': EVERYONE})
call('GET', '/api/models')

ids = {
    'zephyrine': zephyrine_id,
    'lumen': lumen,
    'private': private,
    'lumen_file': lumen_file,
    'orion_file': orion_file,
}
Path(out).write_text(json.dumps(ids, indent=2))
print('kb fixtures ready:', ids)
