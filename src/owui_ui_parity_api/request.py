"""How the chat UI builds a message request, done for an API client.

Open WebUI's chat route doesn't read a model's default tools, features or filters, nor the user's own system prompt
and parameters: the browser adds them to each request. These functions add them the same way, from what Open
WebUI's REST API returns (the model, the user's settings, the server config).
"""

import datetime as dt
import time
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CHAT_RETENTION_MODES = ('keep', 'archive', 'delete')

# A new chat no title task names is titled with this many characters of its first user message.
CHAT_TITLE_CHARS = 30

# Fields this service sets itself; a client value would change how the turn is saved or run.
RESERVED_FIELDS = (
    'messages',
    'stream',
    'stream_options',
    'chat_id',
    'chat_retention',
    'chat_title',
    'folder_id',
    'folder_path',
    'include_output',
    'id',
    'parent_id',
    'user_message',
    'parent_message',
    'session_id',
    'message_ids',
    'assistant_message_id',
    'regeneration_message_id',
    'automation_id',
    'queue',
    'new_chat',
)


class ApiError(Exception):
    """An error answered to the client with its HTTP status."""

    def __init__(self, status: int, detail: str, **extra):
        super().__init__(detail)
        self.status, self.detail, self.extra = status, detail, extra


def validate_request(form_data: dict) -> tuple[str, str]:
    model_id = form_data.get('model')
    if not model_id or not isinstance(model_id, str):
        raise ApiError(400, 'model is required.')
    if form_data.get('tools') or form_data.get('tool_choice'):
        raise ApiError(400, 'Client-side tools are not supported here: pass tool_ids to use Open WebUI tools.')
    retention = form_data.get('chat_retention') or 'keep'
    if retention not in CHAT_RETENTION_MODES:
        raise ApiError(400, f'chat_retention must be one of: {", ".join(CHAT_RETENTION_MODES)}.')
    return model_id, retention


def _content_text_and_images(content) -> tuple[str, list[dict]]:
    """Split OpenAI message content into its text and the image files the chat UI attaches."""
    if content is None:
        return '', []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise ApiError(400, 'Message content must be a string or a list of parts.')

    texts, images = [], []
    for part in content:
        part_type = part.get('type') if isinstance(part, dict) else None
        if part_type == 'text':
            texts.append(part.get('text') or '')
        elif part_type == 'image_url':
            image_url = part.get('image_url')
            url = image_url.get('url') if isinstance(image_url, dict) else image_url
            if url:
                images.append({'type': 'image', 'url': url})
        else:
            raise ApiError(400, f'Unsupported message content part: {part_type}.')
    return '\n'.join(texts), images


def build_chat_messages(messages, model_id: str, user: dict | None = None) -> tuple[list[dict], list[dict]]:
    """The request's system messages, and its other messages as a linear chat history ending with the user's.

    Open WebUI replays a saved chat's turns from its history, so earlier turns must be saved there.
    """
    if not isinstance(messages, list) or not messages:
        raise ApiError(400, 'messages must be a non-empty list.')

    system_messages, history = [], []
    now = int(time.time())
    for message in messages:
        role = message.get('role') if isinstance(message, dict) else None
        if role in ('system', 'developer'):
            text, _ = _content_text_and_images(message.get('content'))
            system_messages.append({'role': 'system', 'content': text})
            continue
        if role == 'tool' or (role == 'assistant' and message.get('tool_calls')):
            raise ApiError(
                400, 'Client-side tool calls are not supported here: Open WebUI runs the model tools itself.'
            )
        if role not in ('user', 'assistant'):
            raise ApiError(400, f'Unsupported message role: {role}.')

        text, images = _content_text_and_images(message.get('content'))
        if images and role != 'user':
            raise ApiError(400, 'Only user messages can carry images.')

        entry = {
            'id': str(uuid4()),
            'parentId': history[-1]['id'] if history else None,
            'childrenIds': [],
            'role': role,
            'content': text,
            'timestamp': now,
        }
        if role == 'user':
            entry['models'] = [model_id]
            if images:
                entry['files'] = images
            if user and user.get('id'):
                entry['user_id'] = user['id']
                entry['user'] = {'id': user['id'], 'name': user.get('name')}
        else:
            entry['done'] = True
            entry['model'] = model_id
        if history:
            history[-1]['childrenIds'].append(entry['id'])
        history.append(entry)

    if not history or history[-1]['role'] != 'user':
        raise ApiError(400, 'The last message must be a user message.')
    return system_messages, history


def _meta(model: dict) -> dict:
    meta = ((model or {}).get('info') or {}).get('meta')
    return meta if isinstance(meta, dict) else {}


def _machine_id(meta: dict):
    # A present current key wins, even when empty (as Open WebUI's machine_id_of).
    return (meta['machineId'] if 'machineId' in meta else meta.get('terminalId')) or None


def model_defaults(model: dict, features_config: dict) -> dict:
    """The model's tools, default filters, machine and default features, as automations resolve them.

    code_interpreter is left out, as in automations: it needs a browser.
    """
    meta = _meta(model)
    defaults = {
        'tool_ids': list(meta.get('toolIds') or []),
        'filter_ids': list(meta.get('defaultFilterIds') or []),
        'machine_id': _machine_id(meta),
    }
    defaults = {key: value for key, value in defaults.items() if value}
    capabilities = meta.get('capabilities') or {}
    enabled = {
        'web_search': features_config.get('enable_web_search'),
        'image_generation': features_config.get('enable_image_generation'),
        'video_generation': features_config.get('enable_video_generation'),
    }
    features = {
        feature: True
        for feature in meta.get('defaultFeatureIds') or []
        if feature in enabled and capabilities.get(feature) and enabled[feature]
    }
    if features:
        defaults['features'] = features
    return defaults


def apply_model_defaults(form_data: dict, model: dict, features_config: dict) -> dict:
    """The request with the model's defaults, unless the client set them."""
    defaults = model_defaults(model, features_config)
    if 'terminal_id' in form_data:  # Former name of machine_id.
        defaults.pop('machine_id', None)
    return {**defaults, **form_data}


def apply_memory_preference(form_data: dict, ui: dict, config: dict) -> dict:
    """Turn memory on when the user has it on in the chat UI, unless the request says otherwise."""
    features = form_data.get('features') or {}
    if 'memory' in features:
        return form_data
    memory = ui.get('memory')
    if memory is None:
        memory = (((config.get('ui') or {}).get('default_interface_settings')) or {}).get('memory')
    if memory is None:
        memory = (config.get('features') or {}).get('enable_memories')
    return {**form_data, 'features': {**features, 'memory': True}} if memory else form_data


def apply_chat_settings(form_data: dict, system_messages: list, chat_params: dict, ui: dict) -> tuple[dict, list]:
    """The request with what the chat UI adds to every message: the user's settings and the chat's own.

    Params: the user's settings, then the chat's (Chat Controls), then the request's. System prompt: the request's
    system messages, else the chat's, else the user's own (Settings > General).
    """
    ui_params = ui.get('params') if isinstance(ui.get('params'), dict) else {}
    params = {**ui_params, **{key: value for key, value in chat_params.items() if value is not None}}
    params['model_controls'] = ui_params.get('model_controls') or {}
    stop = params.get('stop')
    if isinstance(stop, str):
        params['stop'] = [token.strip() for token in stop.split(',') if token.strip()]
    elif not stop:
        params.pop('stop', None)
    request_params = form_data.get('params') if isinstance(form_data.get('params'), dict) else {}
    params = {**params, **request_params}

    if not system_messages:
        system = params.get('system') or ui.get('system')
        if system:
            system_messages = [{'role': 'system', 'content': system}]
    return {**form_data, 'params': params}, system_messages


def prompt_variables(user: dict, ui: dict, language: str, timezone: str | None, client_variables) -> dict:
    """The prompt variables the chat UI sends; the client's own win.

    timezone: the user's own, else this service's setting.
    """
    try:
        zone = ZoneInfo(timezone) if timezone else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    now = dt.datetime.now(zone) if zone else dt.datetime.now().astimezone()
    location = ((user.get('info') or {}).get('location') if ui.get('userLocation') else None) or 'Unknown'
    date, clock = now.strftime('%Y-%m-%d'), now.strftime('%H:%M:%S')
    variables = {
        '{{USER_NAME}}': user.get('name') or 'Unknown',
        '{{USER_EMAIL}}': user.get('email') or 'Unknown',
        '{{USER_LOCATION}}': location,
        '{{CURRENT_DATETIME}}': f'{date} {clock}',
        '{{CURRENT_DATE}}': date,
        '{{CURRENT_TIME}}': clock,
        '{{CURRENT_WEEKDAY}}': ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[
            now.weekday()
        ],
        '{{CURRENT_TIMEZONE}}': str(zone or now.tzinfo),
        '{{USER_LANGUAGE}}': language or 'en-US',
    }
    return {**variables, **(client_variables if isinstance(client_variables, dict) else {})}


def _or_default(value, default):
    return default if value is None else value


def background_tasks(form_data: dict, ui: dict, new_chat: bool, retention: str) -> dict:
    """The title, tags and follow-ups the chat UI asks for, from the user's settings, unless the client chose."""
    if isinstance(form_data.get('background_tasks'), dict):
        tasks = dict(form_data['background_tasks'])
    elif retention == 'delete':
        return {}  # Nobody will see them.
    else:
        tasks = {'follow_up_generation': _or_default(ui.get('autoFollowUps'), True)}
        if new_chat:
            title = ui.get('title') if isinstance(ui.get('title'), dict) else {}
            tasks['title_generation'] = _or_default(title.get('auto'), True)
            tasks['tags_generation'] = _or_default(ui.get('autoTags'), True)
    if form_data.get('chat_title'):
        # Any title task, even a disabled one that titles the chat after its first message, would replace it.
        tasks.pop('title_generation', None)
    return tasks


def chat_title(form_data: dict, tasks: dict, new_chat: bool) -> str | None:
    """The title this service gives a new chat; None leaves it to Open WebUI. A continued chat keeps its title.

    The client's `chat_title`, else, when no title task runs, the first CHAT_TITLE_CHARS characters of the first
    user message: a short, deterministic title (Open WebUI would otherwise title the chat with the whole message).
    Whoever titles the chat, the caller drops `title_generation` from the tasks, as it would replace the title."""
    if not new_chat:
        return None
    if form_data.get('chat_title'):
        return str(form_data['chat_title'])
    if tasks.get('title_generation'):
        return None
    for message in form_data.get('messages') or []:
        if isinstance(message, dict) and message.get('role') == 'user':
            text = ' '.join(_content_text_and_images(message.get('content'))[0].split())
            return text[:CHAT_TITLE_CHARS] or None
    return None


def folder_path_names(path) -> list[str]:
    names = [name.strip() for name in path.split('/')] if isinstance(path, str) else []
    if not names or not all(names):
        raise ApiError(400, 'folder_path must be folder names separated by "/".')
    return names


def last_descendant_id(messages: dict, message_id: str | None) -> str | None:
    """The newest message of the branch shown from message_id (same rule as Open WebUI's _last_descendant_id)."""
    seen = set()
    while message_id in messages and message_id not in seen:
        seen.add(message_id)
        message = messages[message_id]
        child_ids = message.get('childrenIds') if isinstance(message, dict) else []
        child_ids = child_ids if isinstance(child_ids, list) else []
        next_id = next(
            (
                child_id
                for child_id in reversed(child_ids)
                if isinstance(child_id, str)
                and child_id not in seen
                and isinstance(child := messages.get(child_id), dict)
                and child.get('id') == child_id
                and child.get('role')
                and child.get('parentId') == message_id
                # A queued message waits in the queue, not on the branch shown.
                and not (
                    (child.get('meta') or {}).get('status') == 'pending'
                    and (child.get('meta') or {}).get('internal') is not True
                )
            ),
            None,
        )
        if next_id is None:
            return message_id
        message_id = next_id
    return message_id
