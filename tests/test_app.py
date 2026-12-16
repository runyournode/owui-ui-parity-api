"""The proxy against a fake Open WebUI that answers each turn at once."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from owui_ui_parity_api.app import create_app
from owui_ui_parity_api.config import Settings

KEY = {'Authorization': 'Bearer sk-test'}
MODEL = {'id': 'helper', 'name': 'Helper', 'info': {'base_model_id': 'base', 'meta': {'toolIds': ['lookup']}}}


class FakeOpenWebUI:
    def __init__(self):
        self.payloads, self.calls, self.chats = [], [], {}
        self.titles = []  # The titles set_chat_title sent.
        self.permissions = {'chat': {'delete': True}}
        self.reply_output = [
            {
                'type': 'function_call',
                'id': 'fc',
                'call_id': 'fc',
                'name': 'lookup',
                'arguments': '{}',
                'status': 'completed',
            },
            {'type': 'function_call_output', 'id': 'fo', 'call_id': 'fc', 'output': [], 'status': 'completed'},
            {
                'type': 'message',
                'id': 'm',
                'content': [{'type': 'output_text', 'text': 'ORCHID-7731'}],
                'status': 'completed',
            },
        ]
        self.reply_done = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if request.headers.get('authorization') != 'Bearer sk-test':
            return httpx.Response(401, json={'detail': 'Not authenticated'})
        if path == '/api/v1/users/permissions':
            return httpx.Response(200, json=self.permissions)
        if path == '/api/v1/users/user/status':
            return httpx.Response(200, json={'id': 'u1', 'name': 'Ann', 'role': 'user', 'timezone': 'Europe/Paris'})
        if path == '/api/config':
            return httpx.Response(200, json={'features': {}})
        if path == '/api/v1/users/user/settings':
            return httpx.Response(200, json={'ui': {}})
        if path == '/api/models':
            return httpx.Response(200, json={'data': [MODEL]})
        if path == '/api/chat/completions':
            payload = json.loads(request.content)
            self.payloads.append(payload)
            message = {
                'id': payload['id'],
                'role': 'assistant',
                'content': '',
                'output': self.reply_output,
                'done': self.reply_done,
                'usage': {'input_tokens': 20, 'output_tokens': 5},
            }
            self.chats['c1'] = {'id': 'c1', 'chat': {'history': {'messages': {payload['id']: message}}}}
            return httpx.Response(200, json={'status': True, 'run_ids': ['r1'], 'chat_id': 'c1'})
        if path == '/api/v1/chats/c1/runs':
            return httpx.Response(200, json={'run_ids': []})
        if path == '/api/v1/chats/c1' and method == 'GET':
            return httpx.Response(200, json=self.chats['c1'])
        if path == '/api/v1/chats/c1' and method == 'DELETE':
            self.chats.pop('c1')
            return httpx.Response(200, json=True)
        if path in ('/api/v1/chats/c1', '/api/v1/chats/c1/archive'):
            if path == '/api/v1/chats/c1' and method == 'POST':
                self.titles.append(json.loads(request.content)['chat']['title'])
            return httpx.Response(200, json={'id': 'c1'})
        return httpx.Response(404, json={'detail': f'not faked: {method} {path}'})


@pytest.fixture
def owui():
    return FakeOpenWebUI()


@pytest.fixture
def client(owui):
    app = create_app(Settings(owui_url='http://owui', poll_interval=0.01), transport=httpx.MockTransport(owui))
    with TestClient(app) as client:
        yield client


def ask(client, **extra):
    body = {'model': 'helper', 'messages': [{'role': 'user', 'content': 'Code for orchid?'}], **extra}
    return client.post('/v1/chat/completions', json=body, headers=KEY)


def test_answer_runs_as_a_ui_turn(client, owui):
    r = ask(client, include_output=True, chat_title='Smoke')
    assert r.status_code == 200, r.text
    data = r.json()
    assert data['choices'][0]['message']['content'] == 'ORCHID-7731'
    assert data['usage'] == {'prompt_tokens': 20, 'completion_tokens': 5, 'total_tokens': 25}
    assert [i['type'] for i in data['output']] == ['function_call', 'function_call_output', 'message']
    assert data['chat_id'] == 'c1'
    payload = owui.payloads[0]
    assert payload['tool_ids'] == ['lookup']  # The model's tools, as the chat UI sends them.
    assert payload['session_id'].startswith('proxy:') and payload['stream'] is True
    assert payload['user_message']['content'] == 'Code for orchid?'
    assert payload['variables']['{{USER_NAME}}'] == 'Ann'
    assert ('POST', '/api/v1/chats/c1') in owui.calls  # The title.


def test_stream(client):
    with client.stream(
        'POST',
        '/v1/chat/completions',
        json={
            'model': 'helper',
            'messages': [{'role': 'user', 'content': 'Code?'}],
            'stream': True,
            'stream_options': {'include_usage': True},
        },
        headers=KEY,
    ) as r:
        lines = [line for line in r.iter_lines() if line.startswith('data: ')]
    assert lines[-1] == 'data: [DONE]'
    chunks = [json.loads(line[6:]) for line in lines[:-1]]
    text = ''.join((c['choices'][0].get('delta') or {}).get('content') or '' for c in chunks if c.get('choices'))
    assert text == 'ORCHID-7731'
    assert any(c.get('usage') for c in chunks)


def test_delete_chat_after(client, owui):
    assert ask(client, chat_retention='delete').status_code == 200
    assert 'c1' not in owui.chats


QUESTION = 'Par quelle méthode sont obtenues les caractéristiques mécaniques de l’alu pur ?'


def test_untitled_chat_without_title_task_takes_the_question_start(client, owui):
    r = client.post(
        '/v1/chat/completions',
        json={'model': 'helper', 'messages': [{'role': 'user', 'content': QUESTION}], 'background_tasks': {}},
        headers=KEY,
    )
    assert r.status_code == 200, r.text
    assert owui.titles == [QUESTION[:30]]
    assert owui.payloads[0]['background_tasks'] == {}


def test_a_disabled_title_task_does_not_retitle_the_chat(client, owui):
    # Open WebUI would title the chat with the whole message.
    assert ask(client, background_tasks={'title_generation': False, 'tags_generation': True}).status_code == 200
    assert owui.titles == ['Code for orchid?']
    assert owui.payloads[0]['background_tasks'] == {'tags_generation': True}


def test_a_title_task_titles_the_chat(client, owui):
    assert ask(client).status_code == 200  # The user's settings ask for a title.
    assert owui.titles == []
    assert owui.payloads[0]['background_tasks']['title_generation'] is True


def test_chat_title_replaces_the_title_task(client, owui):
    assert ask(client, chat_title='Smoke').status_code == 200
    assert owui.titles == ['Smoke']
    assert 'title_generation' not in owui.payloads[0]['background_tasks']


def test_a_continued_chat_keeps_its_title(client, owui):
    assert ask(client, background_tasks={}).status_code == 200
    owui.titles.clear()
    assert ask(client, chat_id='c1', background_tasks={}, chat_title='Other').status_code == 200
    assert owui.titles == []


def test_delete_needs_permission(client, owui):
    owui.permissions = {'chat': {'delete': False}}
    r = ask(client, chat_retention='delete')
    assert r.status_code == 403
    assert owui.payloads == []


def test_pending_approval_is_a_conflict(client, owui):
    owui.reply_done = False
    owui.reply_output = [
        {'type': 'function_call', 'id': 'fc', 'call_id': 'fc', 'name': 'lookup', 'arguments': '{}', 'status': 'pending'}
    ]
    r = ask(client)
    assert r.status_code == 409
    assert 'lookup needed approval' in r.json()['detail']


def test_needs_a_key(client):
    assert client.post('/v1/chat/completions', json={}).status_code == 401
    r = client.post(
        '/v1/chat/completions', json={'model': 'helper', 'messages': []}, headers={'Authorization': 'Bearer bad'}
    )
    assert r.status_code == 401


def test_models(client):
    data = client.get('/v1/models', headers=KEY).json()
    assert data['object'] == 'list' and data['data'][0]['id'] == 'helper'
