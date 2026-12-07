"""End-to-end checks against a real Open WebUI and model provider, for the proxy or the pipe.

  # proxy: requests go to the proxy, which talks to Open WebUI
  python e2e/check.py proxy --base http://localhost:8000/v1 --owui http://localhost:8080
  # pipe: requests go to Open WebUI itself, with model "ui_parity.<model>"
  python e2e/check.py pipe --owui http://localhost:8080

The API key comes from OWUI_API_KEY. Run e2e/fixtures.py first (model parity-test, with a knowledge base for the
knowledge check). Each check prints OK or FAIL; the exit code is the number of failures.
"""

import argparse
import concurrent.futures as cf
import json
import os
import sys
import time
import traceback
import uuid

import httpx
from openai import APIStatusError, OpenAI

ap = argparse.ArgumentParser()
ap.add_argument('target', choices=['proxy', 'pipe'])
ap.add_argument('--base', help='proxy base URL (…/v1)')
ap.add_argument('--owui', default='http://localhost:8080')
ap.add_argument('--model', default='parity-test')
ap.add_argument('--only', help='comma-separated check names')
ap.add_argument('--skip', default='', help='comma-separated check names to skip')
args = ap.parse_args()

KEY = os.environ['OWUI_API_KEY']
PIPE = args.target == 'pipe'
MODEL = f'ui_parity.{args.model}' if PIPE else args.model
client = OpenAI(base_url=f'{args.owui}/api' if PIPE else args.base, api_key=KEY, timeout=600, max_retries=0)
owui = httpx.Client(base_url=args.owui, headers={'Authorization': f'Bearer {KEY}'}, timeout=60)
CHAT_ID = 'run_chat_id' if PIPE else 'chat_id'  # The pipe can't receive chat_id: Open WebUI takes it out.
checks, results = [], {}


def check(fn):
    checks.append(fn)
    return fn


def ask(question: str, stream: bool = False, stream_options: dict | None = None, **extra):
    return client.chat.completions.create(
        model=MODEL,
        messages=[{'role': 'user', 'content': question}],
        stream=stream,
        **({'stream_options': stream_options} if stream_options else {}),
        extra_body=extra,
    )


def chat(chat_id: str) -> dict | None:
    response = owui.get(f'/api/v1/chats/{chat_id}')
    return response.json() if response.status_code == 200 else None


def stream_text(stream) -> tuple[str, list, dict | None, dict]:
    text, items, usage, last = '', [], None, {}
    for chunk in stream:
        data = chunk.model_dump()
        last = data
        for choice in data.get('choices') or []:
            text += (choice.get('delta') or {}).get('content') or ''
        if data.get('output_item'):
            items.append(data['output_item']['type'])
        if data.get('usage'):
            usage = data['usage']
    return text, items, usage, last


@check
def admin_tool():
    r = ask("Quel est le code secret du mot « orchid » ? Utilise l'outil prévu pour ça.", include_output=True)
    data = r.model_dump()
    assert 'ORCHID-7731' in r.choices[0].message.content, r.choices[0].message.content
    assert 'function_call_output' in [i['type'] for i in data['output']], data['output']
    assert data['usage']['prompt_tokens'] > 0 and data['chat_id'] and data['message_id']


@check
def user_tool_streamed():
    stream = ask(
        "Quel est le code utilisateur du mot « tulip » ? Utilise l'outil prévu pour ça.",
        stream=True,
        stream_options={'include_usage': True},
        include_output=True,
    )
    text, items, usage, _ = stream_text(stream)
    assert 'TULIP-4402' in text, text
    assert 'function_call' in items and 'function_call_output' in items, items
    assert usage and usage['total_tokens'] > 0, usage


@check
def knowledge():
    r = ask('Quel est le nom de code du prototype du projet Zéphyrine ?')
    assert 'hibou-ambre' in r.choices[0].message.content.lower(), r.choices[0].message.content


@check
def builtin_notes():
    r = ask("Quel est le code du coffre-fort de l'atelier ? Cherche dans mes notes.")
    assert 'KESTREL-58' in r.choices[0].message.content, r.choices[0].message.content


@check
def history_from_client():
    r = client.chat.completions.create(
        model=MODEL,
        messages=[
            {'role': 'user', 'content': 'Retiens ce mot : « albatros ». Réponds juste OK.'},
            {'role': 'assistant', 'content': 'OK'},
            {'role': 'user', 'content': "Quel mot t'ai-je demandé de retenir ? Un seul mot."},
        ],
        extra_body={'features': {'memory': False}},
    )
    assert 'albatros' in r.choices[0].message.content.lower(), r.choices[0].message.content
    assert len(chat(r.model_dump()['chat_id'])['chat']['history']['messages']) == 4


@check
def continue_chat():
    first = ask('Le mot de passe est « orchidée ». Réponds juste OK.', features={'memory': False})
    chat_id = first.model_dump()['chat_id']
    second = ask('Quel est le mot de passe ? Un seul mot.', **{CHAT_ID: chat_id, 'features': {'memory': False}})
    assert second.model_dump()['chat_id'] == chat_id
    assert len(chat(chat_id)['chat']['history']['messages']) == 4


@check
def retention():
    archived = ask('Dis bonjour.', chat_retention='archive', background_tasks={}).model_dump()['chat_id']
    deleted = ask('Dis bonjour.', chat_retention='delete').model_dump()['chat_id']
    assert chat(archived)['archived'] is True
    assert chat(deleted) is None


@check
def title_and_folder():
    path = f'e2e-{uuid.uuid4().hex[:6]}/sub'
    r = ask('Dis bonjour.', chat_title='Titre e2e', folder_path=path).model_dump()
    saved = chat(r['chat_id'])
    assert saved['title'] == 'Titre e2e', saved['title']
    folders = owui.get('/api/v1/folders/').json()
    sub = next(f for f in folders if f['id'] == saved['folder_id'])
    parent = next(f for f in folders if f['id'] == sub['parent_id'])
    assert (parent['name'], sub['name']) == tuple(path.split('/'))


@check
def concurrent_folder():
    path = f'e2e-race-{uuid.uuid4().hex[:6]}'
    with cf.ThreadPoolExecutor(8) as pool:
        chats = list(
            pool.map(
                lambda i: ask(f'Réponds exactement : OK {i}', folder_path=path, background_tasks={}).model_dump()[
                    'chat_id'
                ],
                range(8),
            )
        )
    folders = [f for f in owui.get('/api/v1/folders/').json() if f['name'] == path]
    assert len(folders) == 1, f'{len(folders)} folders named {path}'
    assert {chat(c)['folder_id'] for c in chats} == {folders[0]['id']}


@check
def same_chat_at_once():
    chat_id = ask('Dis bonjour.', background_tasks={}).model_dump()[CHAT_ID if not PIPE else 'chat_id']

    def follow_up(i):
        try:
            ask(f'Écris un poème de huit vers numéro {i}.', **{CHAT_ID: chat_id, 'background_tasks': {}})
            return 200
        except APIStatusError as e:
            return e.status_code

    with cf.ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(follow_up, range(2)))
    assert codes == [200, 409], codes


@check
def client_leaves_stream():
    stream = ask('Écris une histoire de 300 mots sur un phare. Sans préambule.', stream=True, background_tasks={})
    first = next(iter(stream)).model_dump()
    chat_id, message_id = first['chat_id'], first['message_id']
    stream.close()
    for _ in range(240):
        message = chat(chat_id)['chat']['history']['messages'].get(message_id) or {}
        if message.get('done'):
            break
        time.sleep(0.5)
    assert message.get('done') and len(message.get('content') or '') > 200, message.get('content')


@check
def bad_requests():
    for body, status in (  # Open WebUI fields go in extra_body, as a client would send them.
        (
            {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'tools': [{'type': 'function', 'function': {'name': 'x'}}],
            },
            400,
        ),
        ({'messages': [{'role': 'assistant', 'content': 'hi'}]}, 400),
        ({'messages': [{'role': 'user', 'content': 'hi'}], 'chat_retention': 'forever'}, 400),
    ):
        if PIPE and 'tools' in body:
            continue  # Open WebUI keeps client tools for itself before the pipe; the pipe drops them.
        known = {k: body[k] for k in ('messages', 'tools') if k in body}
        extra = {k: v for k, v in body.items() if k not in known}
        try:
            client.chat.completions.create(model=MODEL, **known, extra_body=extra)
            raise AssertionError(f'accepted: {body}')
        except APIStatusError as e:
            assert e.status_code == status, (e.status_code, body)


selected = [
    c
    for c in checks
    if (not args.only or c.__name__ in args.only.split(',')) and c.__name__ not in args.skip.split(',')
]
for fn in selected:
    started = time.time()
    try:
        fn()
        results[fn.__name__] = f'OK ({time.time() - started:.1f}s)'
    except Exception as e:  # noqa: BLE001 - any failure is reported, then the next check runs.
        results[fn.__name__] = f'FAIL: {e.__class__.__name__}: {str(e)[:300]}'
        traceback.print_exc()
    print(f'[{fn.__name__}] {results[fn.__name__]}', flush=True)
print(json.dumps(results, indent=2, ensure_ascii=False))
sys.exit(sum(1 for r in results.values() if r.startswith('FAIL')))
