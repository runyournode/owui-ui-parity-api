import pytest

from owui_ui_parity_api.output import get_openai_usage, get_output_items, pending_tool_calls
from owui_ui_parity_api.request import (
    ApiError,
    apply_chat_settings,
    apply_memory_preference,
    apply_model_defaults,
    background_tasks,
    build_chat_messages,
    chat_title,
    folder_path_names,
    last_descendant_id,
    validate_request,
)


@pytest.mark.parametrize(
    'body',
    [
        {},
        {'model': 'm', 'tools': [{'type': 'function'}]},
        {'model': 'm', 'tool_choice': 'auto'},
        {'model': 'm', 'chat_retention': 'forever'},
    ],
)
def test_validate_request_refuses(body):
    with pytest.raises(ApiError) as e:
        validate_request(body)
    assert e.value.status == 400


def test_build_chat_messages_makes_a_linear_history():
    system, history = build_chat_messages(
        [
            {'role': 'system', 'content': 'Be brief.'},
            {'role': 'user', 'content': 'Hi'},
            {'role': 'assistant', 'content': 'Hello'},
            {
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': 'What is this?'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAA'}},
                ],
            },
        ],
        'm',
        {'id': 'u1', 'name': 'Ann'},
    )
    assert system == [{'role': 'system', 'content': 'Be brief.'}]
    assert [m['role'] for m in history] == ['user', 'assistant', 'user']
    assert history[1]['parentId'] == history[0]['id'] and history[0]['childrenIds'] == [history[1]['id']]
    assert history[1]['done'] is True and history[1]['model'] == 'm'
    assert history[2]['files'] == [{'type': 'image', 'url': 'data:image/png;base64,AAA'}]
    assert history[2]['user_id'] == 'u1'


@pytest.mark.parametrize(
    'messages',
    [
        [],
        [{'role': 'assistant', 'content': 'hi'}],
        [{'role': 'user', 'content': 'hi'}, {'role': 'tool', 'content': 'x', 'tool_call_id': '1'}],
        [{'role': 'assistant', 'content': None, 'tool_calls': [{}]}, {'role': 'user', 'content': 'hi'}],
        [{'role': 'user', 'content': [{'type': 'input_audio'}]}],
    ],
)
def test_build_chat_messages_refuses(messages):
    with pytest.raises(ApiError):
        build_chat_messages(messages, 'm')


def test_model_defaults_follow_capabilities_and_config():
    model = {
        'info': {
            'meta': {
                'toolIds': ['t1'],
                'defaultFilterIds': ['f1'],
                'defaultFeatureIds': ['web_search', 'image_generation', 'code_interpreter'],
                'capabilities': {'web_search': True, 'image_generation': True, 'code_interpreter': True},
            }
        }
    }
    config = {'enable_web_search': True, 'enable_image_generation': False}
    assert apply_model_defaults({'model': 'm'}, model, config) == {
        'model': 'm',
        'tool_ids': ['t1'],
        'filter_ids': ['f1'],
        'features': {'web_search': True},
    }
    # The client's own choice wins.
    assert apply_model_defaults({'tool_ids': []}, model, config)['tool_ids'] == []


def test_memory_preference():
    config = {'features': {'enable_memories': True}}
    assert apply_memory_preference({}, {'memory': True}, {})['features'] == {'memory': True}
    assert apply_memory_preference({}, {}, config)['features'] == {'memory': True}
    assert apply_memory_preference({}, {'memory': False}, config) == {}
    assert apply_memory_preference({'features': {'memory': False}}, {'memory': True}, {})['features'] == {
        'memory': False
    }


def test_chat_settings_precedence():
    ui = {'params': {'temperature': 0.1, 'top_p': 0.5}, 'system': 'user prompt'}
    form, system = apply_chat_settings({'params': {'top_p': 0.9}}, [], {'temperature': 0.7, 'stop': 'a, b'}, ui)
    assert form['params']['temperature'] == 0.7 and form['params']['top_p'] == 0.9
    assert form['params']['stop'] == ['a', 'b']
    assert system == [{'role': 'system', 'content': 'user prompt'}]
    _, system = apply_chat_settings({}, [{'role': 'system', 'content': 'mine'}], {}, ui)
    assert system == [{'role': 'system', 'content': 'mine'}]


def test_background_tasks():
    assert background_tasks({}, {}, True, 'keep') == {
        'follow_up_generation': True,
        'title_generation': True,
        'tags_generation': True,
    }
    assert background_tasks({}, {'autoFollowUps': False}, False, 'keep') == {'follow_up_generation': False}
    assert background_tasks({}, {}, True, 'delete') == {}
    assert 'title_generation' not in background_tasks({'chat_title': 'T'}, {}, True, 'keep')


def test_chat_title():
    user = [
        {'role': 'system', 'content': 'S'},
        {'role': 'user', 'content': '  Par quelle\nméthode   sont obtenues les caractéristiques ?'},
    ]
    # No title task: the first 30 characters of the first user message, spaces collapsed.
    assert chat_title({'messages': user}, {}, True) == 'Par quelle méthode sont obtenu'
    assert chat_title({'messages': user}, {'title_generation': False}, True) == 'Par quelle méthode sont obtenu'
    # A title task titles it.
    assert chat_title({'messages': user}, {'title_generation': True}, True) is None
    # The client's title wins, over the task too.
    assert chat_title({'chat_title': 'T', 'messages': user}, {'title_generation': True}, True) == 'T'
    # A continued chat keeps its title.
    assert chat_title({'chat_title': 'T', 'messages': user}, {}, False) is None
    assert chat_title({'messages': user}, {}, False) is None
    # Only the first user message counts, and an image carries no text.
    image_first = [
        {'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAA'}}]},
        {'role': 'user', 'content': 'Second'},
    ]
    assert chat_title({'messages': image_first}, {}, True) is None
    assert chat_title({'messages': [{'role': 'user', 'content': '   '}]}, {}, True) is None


def test_folder_path_names():
    assert folder_path_names(' a / b ') == ['a', 'b']
    for bad in ('', 'a//b', '/a', None):
        with pytest.raises(ApiError):
            folder_path_names(bad)


def test_last_descendant_id_skips_queued_messages():
    messages = {
        'u1': {'id': 'u1', 'role': 'user', 'parentId': None, 'childrenIds': ['a1']},
        'a1': {'id': 'a1', 'role': 'assistant', 'parentId': 'u1', 'childrenIds': ['u2', 'q']},
        'u2': {'id': 'u2', 'role': 'user', 'parentId': 'a1', 'childrenIds': []},
        'q': {'id': 'q', 'role': 'user', 'parentId': 'a1', 'childrenIds': [], 'meta': {'status': 'pending'}},
    }
    assert last_descendant_id(messages, 'u1') == 'u2'
    assert last_descendant_id(messages, 'missing') == 'missing'  # As upstream: callers check membership.


def test_output_items_usage_and_pending_calls():
    output = [
        {'type': 'reasoning', 'id': 'r', 'summary': [], 'status': 'completed'},
        {'type': 'function_call', 'id': 'h', 'call_id': 'h', 'name': 'x', 'arguments': '{}', 'hidden': True},
        {'type': 'function_call_output', 'id': 'ho', 'call_id': 'h', 'output': []},
        {'type': 'function_call', 'id': 'c', 'call_id': 'c', 'name': 'lookup', 'arguments': '{}', 'status': 'pending'},
        {'type': 'message', 'id': 'm', 'content': [{'type': 'output_text', 'text': 'Hi'}], 'status': 'completed'},
    ]
    assert [i['id'] for i in get_output_items(output)] == ['r', 'c', 'm']
    assert [c['name'] for c in pending_tool_calls(output)] == ['lookup']
    assert get_openai_usage({'usage': {'input_tokens': 10, 'output_tokens': 3, 'prompt_tokens': 4}}) == {
        'prompt_tokens': 10,
        'completion_tokens': 3,
        'total_tokens': 13,
    }
    assert get_openai_usage({}) is None
