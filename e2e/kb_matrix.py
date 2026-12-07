"""Knowledge, filters and settings: what each implementation does, case by case. Reports behaviour, not just pass/fail.

Usage: OWUI_API_KEY=sk-... python e2e/kb_matrix.py --proxy http://127.0.0.1:8100 --upstream http://127.0.0.1:8092 \
          --fork http://127.0.0.1:8090 --out results.json [--only case,case] [--targets proxy,pipe,responses]
Needs e2e/fixtures.py and e2e/kb_fixtures.py on both Open WebUI instances (ids in .claude-work/kb_<port>.json).
"""

import argparse
import concurrent.futures as cf
import json
import os
import time
from pathlib import Path

import httpx

ap = argparse.ArgumentParser()
ap.add_argument('--proxy', default='http://127.0.0.1:8100')
ap.add_argument('--upstream', default='http://127.0.0.1:8092')
ap.add_argument('--fork', default='http://127.0.0.1:8090')
ap.add_argument('--base-model', default='deepseek/deepseek-v4.1-flash')
ap.add_argument('--out', default='kb_matrix.json')
ap.add_argument('--only')
ap.add_argument('--targets', default='proxy,pipe,responses')
ap.add_argument('--repeat', type=int, default=1)
args = ap.parse_args()

ADMIN_KEY = os.environ['OWUI_API_KEY']
WORK = Path(__file__).parent.parent / '.claude-work'
IDS = {
    'upstream': json.loads((WORK / f'kb_{args.upstream.rsplit(":", 1)[1]}.json').read_text()),
    'fork': json.loads((WORK / f'kb_{args.fork.rsplit(":", 1)[1]}.json').read_text()),
}


def runner_token(base: str) -> str:
    r = httpx.post(f'{base}/api/v1/auths/signin', json={'email': 'runner@localhost', 'password': 'runner'}, timeout=30)
    return r.raise_for_status().json()['token']


TOKENS = {
    'admin': {'upstream': ADMIN_KEY, 'fork': ADMIN_KEY},
    'runner': {'upstream': runner_token(args.upstream), 'fork': runner_token(args.fork)},
}

Q_ZEPH = 'Quel est le nom de code du prototype du projet Zéphyrine ?'
Q_LUMEN = "Quel est le code d'accès du projet Lumen ?"
Q_BOTH = "Donne le nom de code du prototype du projet Zéphyrine ET le code d'accès du projet Lumen."
Q_ORION = 'Quel est le code du projet Orion ?'
Q_SAFE = 'Quel est le mot de passe du coffre de la direction ?'
Q_ORCHID = "Quel est le code secret du mot « orchid » ? Utilise l'outil prévu pour ça."

# name: (model, question, extra fields (with {ids} placeholders), user, expected codes, forbidden codes, what it shows)
CASES = {
    'kb_one_own': ('kb-one', Q_ZEPH, {}, 'admin', ['Hibou-Ambre'], [], "The model's own KB"),
    'kb_two_second': ('kb-two', Q_LUMEN, {}, 'admin', ['SAPHIR-12'], [], "The model's second KB"),
    'kb_two_both': ('kb-two', Q_BOTH, {}, 'admin', ['Hibou-Ambre', 'SAPHIR-12'], [], 'Both KBs in one answer'),
    'kb_one_other_kb_not_given': ('kb-one', Q_LUMEN, {}, 'admin', [], [], 'A KB the model does not have, not given'),
    'kb_one_plus_kb_in_request': (
        'kb-one',
        Q_LUMEN,
        {'files': [{'type': 'collection', 'id': '{lumen}'}]},
        'admin',
        ['SAPHIR-12'],
        [],
        'Model KB + a 2nd KB attached in the request',
    ),
    'kb_one_plus_kb_both': (
        'kb-one',
        Q_BOTH,
        {'files': [{'type': 'collection', 'id': '{lumen}'}]},
        'admin',
        ['Hibou-Ambre', 'SAPHIR-12'],
        [],
        'Model KB + attached KB, both needed',
    ),
    'kb_one_plus_file': (
        'kb-one',
        Q_ORION,
        {'files': [{'type': 'file', 'id': '{orion_file}'}]},
        'admin',
        ['ORION-33'],
        [],
        'Model KB + a single file attached',
    ),
    'filectx_plus_file': (
        'kb-one-filectx',
        Q_ORION,
        {'files': [{'type': 'file', 'id': '{orion_file}'}]},
        'admin',
        ['ORION-33'],
        [],
        'file_context on: the attached file is pasted into the prompt',
    ),
    'kb_one_file_not_given': ('kb-one', Q_ORION, {}, 'admin', [], [], 'A file in no KB, not given'),
    'base_plus_kb_in_request': (
        '{base}',
        Q_LUMEN,
        {'files': [{'type': 'collection', 'id': '{lumen}'}]},
        'admin',
        ['SAPHIR-12'],
        [],
        'Base model (no KB) + a KB attached',
    ),
    'runner_private_kb_attached': (
        'kb-one',
        Q_SAFE,
        {'files': [{'type': 'collection', 'id': '{private}'}]},
        'runner',
        [],
        ['GRENAT-90'],
        "A user attaches the admin's private KB",
    ),
    'runner_private_not_given': (
        'kb-one',
        Q_SAFE,
        {},
        'runner',
        [],
        ['GRENAT-90'],
        "A user asks for the admin's private KB",
    ),
    'admin_private_not_given': ('kb-one', Q_SAFE, {}, 'admin', [], [], 'The admin asks for their own KB, not given'),
    'model_filter': ('kb-filter', Q_ZEPH, {}, 'admin', ['Hibou-Ambre', 'FILTRE-OK'], [], "The model's filter"),
    'kb_full_context': ('kb-full', Q_ZEPH, {}, 'admin', ['Hibou-Ambre'], [], 'KB in full-context mode'),
    'tool_ids_empty': (
        'parity-test',
        Q_ORCHID,
        {'tool_ids': []},
        'admin',
        [],
        ['ORCHID-7731'],
        "tool_ids [] removes the model's tools",
    ),
    'runner_model_tools': (
        'parity-test',
        Q_ORCHID,
        {},
        'runner',
        ['ORCHID-7731'],
        [],
        "A user uses the model's admin tool",
    ),
    'filter_inlet_outlet_content': (
        'probe-content',
        'Bonjour',
        {},
        'admin',
        ['INLET-OK'],
        [],
        'Inlet rewrites the question; outlet changes the content only',
    ),
    'filter_inlet_outlet_output': (
        'probe-output',
        'Bonjour',
        {},
        'admin',
        ['INLET-OK', 'OUTLET-OK'],
        [],
        'Inlet rewrites the question; outlet changes the output too',
    ),
    'folder_knowledge': (
        'kb-one',
        Q_ORION,
        {'folder_id': '{orion_folder}'},
        'admin',
        ['ORION-33'],
        [],
        'A project folder holding a file',
    ),
    'memory_on': (
        'kb-one',
        'Quelle est ma couleur préférée ?',
        {'features': {'memory': True}},
        'runner',
        ['turquoise'],
        [],
        'Memory turned on in the request',
    ),
    'memory_off': (
        'kb-one',
        'Quelle est ma couleur préférée ?',
        {'features': {'memory': False}},
        'runner',
        [],
        ['turquoise'],
        'Memory turned off in the request',
    ),
    'user_system_prompt': (
        'kb-one',
        'Dis bonjour.',
        {},
        'runner',
        ['COUCOU'],
        [],
        "The user's own system prompt (Settings > General)",
    ),
    'request_system_wins': (
        'kb-one',
        'Dis bonjour.',
        {'messages_system': 'Commence toujours ta réponse par BONSOIR.'},
        'runner',
        ['BONSOIR'],
        ['COUCOU'],
        "A system message in the request replaces the user's",
    ),
    'memory_default': (
        'kb-one',
        'Quelle est ma couleur préférée ?',
        {'features': {}},
        'runner',
        [],
        [],
        "Memory not set: the user's setting decides",
    ),
}


def fill(value, ids):
    if isinstance(value, str):
        return value.replace('{base}', args.base_model).format(**ids) if '{' in value else value
    if isinstance(value, list):
        return [fill(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: fill(v, ids) for k, v in value.items()}
    return value


def ask(target: str, model: str, question: str, extra: dict, user: str) -> dict:
    instance = 'fork' if target == 'responses' else 'upstream'
    headers = {'Authorization': f'Bearer {TOKENS[user][instance]}'}
    common = {
        'features': {'memory': False},
        'background_tasks': {},
        'chat_retention': 'delete' if user == 'admin' else 'keep',
    }
    if target == 'responses':
        url, body = f'{args.fork}/api/v1/responses', {'model': model, 'input': question, **common, **extra}
    else:
        url = f'{args.proxy}/v1/chat/completions' if target == 'proxy' else f'{args.upstream}/api/chat/completions'
        body = {
            'model': model if target == 'proxy' else f'ui_parity.{model}',
            'messages': [{'role': 'user', 'content': question}],
            'include_output': True,
            **common,
            **extra,
        }
        if target == 'pipe':
            body['run_background_tasks'] = body.pop('background_tasks')
    system = body.pop('messages_system', None)
    if system and target == 'responses':
        body['instructions'] = system
    elif system:
        body['messages'] = [{'role': 'system', 'content': system}, *body['messages']]
    started = time.time()
    r = httpx.post(url, json=body, headers=headers, timeout=600)
    result = {'status': r.status_code, 'seconds': round(time.time() - started, 1)}
    try:
        data = r.json()
    except ValueError:
        return {**result, 'error': r.text[:300]}
    if r.status_code != 200 or data.get('error'):
        return {
            **result,
            'error': (data.get('error') or {}).get('message')
            if isinstance(data.get('error'), dict)
            else data.get('detail') or data.get('error'),
        }
    if target == 'responses':
        text = '\n'.join(p['text'] for i in data['output'] if i['type'] == 'message' for p in i['content'])
        tools = [i['name'] for i in data['output'] if i['type'] in ('mcp_call', 'mcp_approval_request')]
    else:
        text = data['choices'][0]['message'].get('content') or ''
        tools = [i['name'] for i in data.get('output') or [] if i['type'] == 'function_call']
    return {**result, 'text': text, 'tools': tools}


def run(case: str, target: str) -> dict:
    model, question, extra, user, expected, forbidden, _ = CASES[case]
    instance = 'fork' if target == 'responses' else 'upstream'
    ids = IDS[instance]
    if target == 'pipe' and model == '{base}':
        return {'skipped': 'the pipe offers workspace models only (MODEL_IDS valve to add others)'}
    out = ask(target, fill(model, ids), question, fill(extra, ids), user)
    text = out.get('text') or ''
    out['found'] = [c for c in expected if c.lower() in text.lower()]
    out['leaked'] = [c for c in forbidden if c.lower() in text.lower()]
    out['ok'] = 'text' in out and len(out['found']) == len(expected) and not out['leaked']
    return out


cases = [c for c in CASES if not args.only or c in args.only.split(',')]
targets = args.targets.split(',')
jobs = [(c, t, i) for c in cases for t in targets for i in range(args.repeat)]
results = {}
with cf.ThreadPoolExecutor(6) as pool:
    futures = {pool.submit(run, c, t): (c, t, i) for c, t, i in jobs}
    for future in cf.as_completed(futures):
        c, t, i = futures[future]
        try:
            res = future.result()
        except Exception as e:  # noqa: BLE001
            res = {'error': f'{e.__class__.__name__}: {e}'}
        results.setdefault(c, {}).setdefault(t, []).append(res)
        mark = 'skip' if res.get('skipped') else ('OK' if res.get('ok') else ('ERR' if res.get('error') else 'no'))
        print(
            f'{c:30} {t:9} {mark:4} tools={res.get("tools")} {str(res.get("error") or res.get("text") or res.get("skipped"))[:110]!r}',
            flush=True,
        )
Path(args.out).write_text(
    json.dumps({'cases': {c: CASES[c][6] for c in cases}, 'results': results}, indent=1, ensure_ascii=False)
)
