"""
title: UI parity runs
author: runyournode
author_url: https://github.com/runyournode/owui-ui-parity-api
version: 0.1.0
license: Apache-2.0
required_open_webui_version: 0.14.0
description: Ask any model over the API and get the answer the chat UI would give. Each request runs as a saved chat turn, server-side, with the model's tools, knowledge, filters and settings, then returns the final answer.
"""

# Install: Admin Panel > Functions > + (or import this file), id "ui_parity", then enable it.
# Call:    POST /api/chat/completions with model "ui_parity.<model id>", e.g. "ui_parity.my-rag-model".
#
# Open WebUI takes some fields out of the request body before a pipe sees them, so three have other names here:
#   run_chat_id           continue this chat (instead of chat_id)
#   run_background_tasks  title, tags and follow-ups to generate (instead of background_tasks)
#   folder_id, filter_ids are read from the request metadata, under their usual names.
# The other fields work as in the proxy: folder_path, chat_title, chat_retention (keep|archive|delete),
# include_output, features, tool_ids, files, params, variables, stream, stream_options.
#
# This file uses Open WebUI's internal Python API, which changes between releases: check
# required_open_webui_version and the project page when upgrading.

import asyncio
import datetime as dt
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import ClassVar
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from open_webui.constants import ERROR_MESSAGES
from open_webui.env import REDIS_KEY_PREFIX
from open_webui.internal.db import get_async_db
from open_webui.models.chats import ChatForm, Chats
from open_webui.models.config import Config
from open_webui.models.folders import FolderForm, Folders
from open_webui.models.users import Users
from open_webui.runs import get_response_streams_by_chat_id, has_active_runs, stop_run
from open_webui.runs import runs as running_runs
from open_webui.utils.access_control import has_permission
from open_webui.utils.access_control.folders import has_folder_write_access
from open_webui.utils.misc import chat_completion_message_template, chat_completion_template, get_output_text
from open_webui.utils.models import get_all_models
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

CHAT_RETENTION_MODES = ('keep', 'archive', 'delete')
STREAM_POLL_INTERVAL = 0.2
STREAM_KEEPALIVE_INTERVAL = 15
FOLDER_LOCK_TIMEOUT = 10
_locks: dict[tuple, asyncio.Lock] = {}

# A new chat no title task names is titled with this many characters of its first user message.
CHAT_TITLE_CHARS = 30

# Fields this route sets itself; a client value would change how the turn is saved or run.
RESERVED_FIELDS = (
    'messages',
    'stream',
    'stream_options',
    'chat_id',
    'chat_retention',
    'chat_title',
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


# --- Tool approvals (as Open WebUI's utils/tool_approval.py, which only some releases have) ---


def pending_tool_calls(output):
    result_ids = {item.get('call_id') for item in output if item.get('type') == 'function_call_output'}
    return [
        item
        for item in output
        if item.get('type') == 'function_call'
        and (item.get('call_id') or item.get('id')) not in result_ids
        and item.get('status') in {'pending', 'queued', 'requires_approval', 'in_progress'}
    ]


async def close_pending_tool_calls(
    chat_id: str, message_id: str, user_id: str, reason: str = 'needed approval, and nobody was there to give it'
) -> str:
    """Reject a reply's pending tool calls and close it, as automations do for runs nobody is there to approve."""
    from open_webui.socket.main import get_event_emitter

    async with Chats.edit_message_output(chat_id, message_id) as message:
        names = []
        for call in pending_tool_calls(message.get('output') or []):
            call['status'] = 'rejected'
            names.append(call.get('name') or 'A tool')
            message['output'].append(
                {
                    'type': 'function_call_output',
                    'id': f'fco_{call.get("call_id")}',
                    'call_id': call.get('call_id'),
                    'output': [{'type': 'input_text', 'text': f'Error: tool call {reason}.'}],
                    'status': 'rejected',
                }
            )
        message['done'] = True
        message['error'] = {'content': f'{", ".join(names)} {reason}.'}
    emitter = await get_event_emitter(
        {'user_id': user_id, 'chat_id': chat_id, 'message_id': message_id}, update_db=False
    )
    if emitter:
        await emitter({'type': 'chat:active', 'data': {'active': False}})
    return message['error']['content']


def _content_text_and_images(content) -> tuple[str, list[dict]]:
    """Split OpenAI message content into its text and the image files the chat UI attaches."""
    if content is None:
        return '', []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'Message content must be a string or a list of parts.')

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
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f'Unsupported message content part: {part_type}.')
    return '\n'.join(texts), images


def build_chat_messages(messages: list, model_id: str, user=None) -> tuple[list[dict], list[dict]]:
    """The request's system messages, and its other messages as a linear chat history ending with the user's.

    The pipeline replays a saved chat's turns from its history, so earlier turns must be saved there.
    """
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'messages must be a non-empty list.')

    system_messages, history = [], []
    now = int(time.time())
    for message in messages:
        role = message.get('role') if isinstance(message, dict) else None
        if role in ('system', 'developer'):
            text, _ = _content_text_and_images(message.get('content'))
            system_messages.append({'role': 'system', 'content': text})
            continue
        if role == 'tool' or (role == 'assistant' and message.get('tool_calls')):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                'Client-side tool calls are not supported here: Open WebUI runs the model tools itself.',
            )
        if role not in ('user', 'assistant'):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f'Unsupported message role: {role}.')

        text, images = _content_text_and_images(message.get('content'))
        if images and role != 'user':
            raise HTTPException(status.HTTP_400_BAD_REQUEST, 'Only user messages can carry images.')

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
            if user is not None:
                entry['user_id'] = user.id
                entry['user'] = {'id': user.id, 'name': user.name}
        else:
            entry['done'] = True
            entry['model'] = model_id
        if history:
            history[-1]['childrenIds'].append(entry['id'])
        history.append(entry)

    if not history or history[-1]['role'] != 'user':
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'The last message must be a user message.')
    return system_messages, history


def get_reply_text(message: dict) -> str:
    return get_output_text(message.get('output')) or (
        message.get('content') if isinstance(message.get('content'), str) else ''
    )


def _item_text(item: dict) -> str:
    """A message's or reasoning item's text (a reasoning item without text gives its summary)."""
    parts = item.get('content') or (item.get('summary') if item.get('type') == 'reasoning' else None) or []
    if not isinstance(parts, list):
        return ''
    return ''.join(str(part['text']) for part in parts if isinstance(part, dict) and part.get('text') is not None)


def get_reasoning_text(output: list | None) -> str:
    """The model's reasoning across the turn, from the output's reasoning items."""
    texts = [
        _item_text(item)
        for item in (output if isinstance(output, list) else [])
        if isinstance(item, dict) and item.get('type') == 'reasoning'
    ]
    return '\n'.join(text for text in texts if text.strip())


# The Responses API fields kept for each item type; the rest is Open WebUI's display data.
OUTPUT_ITEM_FIELDS = {
    'reasoning': ('content', 'summary'),
    'function_call': ('call_id', 'name', 'arguments'),
    'function_call_output': ('call_id', 'output'),
    'message': ('role', 'content'),
}


def get_output_items(output: list | None) -> list[dict]:
    """The turn as Responses API items, in order: reasoning, tool calls, their results and messages.

    Calls Open WebUI hides in the chat (and their results) are left out, as are other item types.
    """
    items = [item for item in output if isinstance(item, dict)] if isinstance(output, list) else []
    hidden = {item.get('call_id') for item in items if item.get('type') == 'function_call' and item.get('hidden')}
    return [
        {key: item[key] for key in ('type', 'id', *fields, 'status') if item.get(key) is not None}
        for item in items
        if (fields := OUTPUT_ITEM_FIELDS.get(item.get('type'))) is not None
        and (item.get('call_id') is None or item['call_id'] not in hidden)
    ]


def get_openai_usage(message: dict) -> dict | None:
    usage = message.get('usage')
    if not isinstance(usage, dict):
        return None
    # input/output_tokens add up every model call of the turn; prompt/completion_tokens are only the last one's.
    prompt_tokens = usage.get('input_tokens', usage.get('prompt_tokens'))
    completion_tokens = usage.get('output_tokens', usage.get('completion_tokens'))
    if prompt_tokens is None and completion_tokens is None:
        return None
    details = {
        # Summed over the turn's calls: cached prompt tokens, reasoning tokens…
        key: usage[key]
        for key in ('prompt_tokens_details', 'completion_tokens_details')
        if isinstance(usage.get(key), dict) and usage[key]
    }
    return {
        'prompt_tokens': prompt_tokens or 0,
        'completion_tokens': completion_tokens or 0,
        'total_tokens': usage.get('total_tokens') or (prompt_tokens or 0) + (completion_tokens or 0),
        **details,
    }


async def _can_delete_chats(user) -> bool:
    return user.role == 'admin' or await has_permission(user.id, 'chat.delete', await Config.get('user.permissions'))


async def _check_retention_allowed(retention: str, user, chat_owner_id: str | None):
    if retention == 'keep':
        return
    if chat_owner_id is not None and chat_owner_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, 'Only your own chats can be archived or deleted.')
    if retention == 'delete' and not await _can_delete_chats(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, ERROR_MESSAGES.ACCESS_PROHIBITED)


async def apply_chat_retention(request: Request, chat_id: str, retention: str, user):
    """Archive or delete the run's chat the same way the chat routes do."""
    if retention == 'keep':
        return
    from open_webui.routers.chats import archive_chat_by_id, delete_chat_by_id

    try:
        async with get_async_db() as db:
            if retention == 'delete':
                await delete_chat_by_id(request, chat_id, user=user, db=db)
            else:
                chat = await Chats.get_chat_by_id_and_user_id(chat_id, user.id, db=db)
                if chat and not chat.archived:
                    await archive_chat_by_id(request, chat_id, user=user, db=db)
    except Exception:
        log.exception('Failed to %s chat %s after an API run', retention, chat_id)


async def _finish_reply(chat_id: str, message_id: str, user) -> tuple[dict, str | None, int]:
    """The saved reply, its error and the error's status, closing tool calls left waiting for an approval."""
    message = await Chats.get_message_by_id_and_message_id(chat_id, message_id) or {}
    if not message.get('done') and pending_tool_calls(message.get('output') or []):
        # Nobody is there to approve: the caller can resolve them or run the tool without approval.
        error = await close_pending_tool_calls(chat_id, message_id, user.id)
        message = await Chats.get_message_by_id_and_message_id(chat_id, message_id) or message
        return message, error, status.HTTP_409_CONFLICT

    error = message.get('error')
    if isinstance(error, dict):
        error = error.get('content') or error.get('message') or json.dumps(error)
    if not error and not message.get('done'):
        error = 'The reply did not complete.'
    return message, (str(error) if error else None), status.HTTP_502_BAD_GATEWAY


async def _get_live_output(request: Request, chat_id: str, message_id: str) -> list | None:
    for stream in await get_response_streams_by_chat_id(request.app.state.redis, chat_id):
        if stream.get('message_id') == message_id:
            return stream.get('output') or []
    return None


def _folder_path_names(path) -> list[str]:
    names = [name.strip() for name in path.split('/')] if isinstance(path, str) else []
    if not names or not all(names):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'folder_path must be folder names separated by "/".')
    return names


async def _create_folder(request: Request, user, name: str, parent_id: str | None):
    from open_webui.routers.folders import check_folders_permission

    await check_folders_permission(request, user)
    folder = await Folders.insert_new_folder(user.id, FolderForm(name=name), parent_id)
    # Another request may have created it meanwhile.
    folder = folder or await Folders.get_folder_by_parent_id_and_user_id_and_name(parent_id, user.id, name)
    if folder is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f'Could not create the folder {name}.')
    return folder


def _lock(request: Request, *key):
    """A lock shared across workers and replicas when Redis is set up, else within this process."""
    redis = getattr(request.app.state, 'redis', None)
    if redis:
        digest = hashlib.sha256('/'.join(str(part) for part in key).encode()).hexdigest()
        return redis.lock(
            f'{REDIS_KEY_PREFIX}:ui_parity:lock:{digest}',
            timeout=FOLDER_LOCK_TIMEOUT,
            blocking_timeout=FOLDER_LOCK_TIMEOUT,
        )
    return _locks.setdefault(key, asyncio.Lock())


def _folder_lock(request: Request, user, name: str, parent_id: str | None):
    """Held while a folder_path segment is looked up and created, so concurrent runs naming the same new path
    don't each create a copy of it."""
    return _lock(request, 'folder', user.id, parent_id, name.lower())


class _NoLock:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


async def _path_folder(request: Request, user, name: str, parent_id: str | None, missing: str | None):
    """One folder of a folder_path. A missing one is created, or refused with the error `missing` when given."""
    async with _folder_lock(request, user, name, parent_id):
        folder = await Folders.get_folder_by_parent_id_and_user_id_and_name(parent_id, user.id, name)
        if folder is not None:
            return folder
        if missing:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, missing)
        return await _create_folder(request, user, name, parent_id)


async def resolve_folder(request: Request, form_data: dict, user, create: bool) -> str | None:
    """The folder named by folder_id and/or folder_path. A folder_path missing folders is created when allowed.

    folder_id must be a folder the user can write to. folder_path is looked up among the user's own folders,
    by name as in the sidebar; when both are given they must name the same folder.
    """
    folder_id, path = form_data.get('folder_id'), form_data.get('folder_path')
    if folder_id is not None and (
        not await Folders.get_folder_by_id(folder_id) or not await has_folder_write_access(user.id, folder_id)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Folder not found.')
    if path is None:
        return folder_id

    missing = None
    if folder_id is not None:
        missing = 'folder_id and folder_path name different folders.'
    elif not create:
        missing = 'The chat is not in this folder.'
    parent_id = None
    for name in _folder_path_names(path):
        parent_id = (await _path_folder(request, user, name, parent_id, missing)).id
    if folder_id is not None and parent_id != folder_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'folder_id and folder_path name different folders.')
    return parent_id


@dataclass
class _ChatTarget:
    """Where the turn goes: the chat (None: the pipeline creates it), the chat this route created, the parent."""

    chat_id: str | None = None
    created_chat_id: str | None = None
    parent_id: str | None = None
    folder_id: str | None = None
    params: dict = field(default_factory=dict)  # The chat's own settings (Chat Controls in the UI).

    @property
    def new(self) -> bool:
        return self.chat_id is None or self.created_chat_id is not None


async def _prepare_chat(
    request: Request,
    form_data: dict,
    user,
    model_id: str,
    retention: str,
    earlier_turns: list,
    title: str | None = None,
):
    """The chat the turn runs in: a saved chat to continue, or a new one (in a folder if asked)."""
    chat_id = form_data.get('chat_id') or None
    if chat_id:
        # Continue a saved chat: it already holds the earlier turns, so only the last user message is new.
        chat = await Chats.get_chat_metadata_by_id(chat_id)
        if not chat or not await Chats.has_chat_access(chat_id, user, permission='write', chat=chat):
            raise HTTPException(status.HTTP_404_NOT_FOUND, ERROR_MESSAGES.NOT_FOUND)
        await _check_retention_allowed(retention, user, chat.user_id)
        # A chat stays in its folder, as in the UI: naming another one is a mistake, not a move.
        if (form_data.get('folder_id') or form_data.get('folder_path')) and (
            await resolve_folder(request, form_data, user, create=False) != chat.folder_id
        ):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, 'The chat is not in this folder.')
        messages_map = await Chats.get_messages_map_by_chat_id(chat_id) or {}
        current_id = chat.current_message_id
        parent_id = Chats._last_descendant_id(messages_map, current_id) if current_id in messages_map else None
        # As in the UI, a finished reply can be followed up while its title, tags or follow-ups still generate.
        last = messages_map.get(parent_id) or {}
        replying = last.get('role') != 'assistant' or not last.get('done')
        if parent_id and replying and await has_active_runs(request.app.state.redis, chat_id):
            raise HTTPException(status.HTTP_409_CONFLICT, 'A reply is still running in this chat.')
        params = (chat.chat or {}).get('params') if isinstance(chat.chat, dict) else None
        return _ChatTarget(chat_id, None, parent_id, chat.folder_id, params if isinstance(params, dict) else {})

    await _check_retention_allowed(retention, user, None)
    folder_id = await resolve_folder(request, form_data, user, create=True)
    if not earlier_turns:
        # A single message: the pipeline creates the chat, as for a new chat in the UI.
        return _ChatTarget(folder_id=folder_id)

    # A conversation the client kept itself: save its earlier turns as a new chat, then continue it.
    chat_id = str(uuid4())
    await Chats.insert_new_chat(
        chat_id,
        user.id,
        ChatForm(
            folder_id=folder_id,
            chat={
                'id': chat_id,
                'title': title or 'New Chat',
                'models': [model_id],
                'params': {},
                'history': {
                    'currentId': earlier_turns[-1]['id'],
                    'messages': {message['id']: message for message in earlier_turns},
                },
                'messages': [{'role': m['role'], 'content': m['content']} for m in earlier_turns],
                'tags': [],
                'timestamp': int(time.time() * 1000),
            },
        ),
    )
    return _ChatTarget(chat_id, chat_id, earlier_turns[-1]['id'], folder_id)


@dataclass
class _Run:
    """A started turn: its chat, its reply and the task producing it."""

    request: Request
    user: object
    model_id: str
    retention: str
    chat_id: str
    message_id: str
    run_id: str | None
    include_output: bool = False

    @property
    def task(self) -> asyncio.Task | None:
        return running_runs.get(self.run_id) if self.run_id else None

    @property
    def ids(self) -> dict:
        return {'chat_id': self.chat_id, 'message_id': self.message_id}

    async def wait(self, timeout: float | None = None):
        # asyncio.wait never cancels the run, even when this request is cancelled.
        task = self.task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=timeout)

    def running(self) -> bool:
        task = self.task
        return task is not None and not task.done()

    async def finish(self) -> tuple[dict, str | None, int]:
        reply = await _finish_reply(self.chat_id, self.message_id, self.user)
        await apply_chat_retention(self.request, self.chat_id, self.retention, self.user)
        return reply

    async def finish_after_disconnect(self):
        """The client left early: the run goes on, and the chat is kept, archived or deleted after it."""
        if self.retention == 'delete' and self.running():
            await stop_run(self.request.app.state.redis, self.run_id)
        await self.wait()
        await apply_chat_retention(self.request, self.chat_id, self.retention, self.user)

    def chunk(self, delta: dict, finish_reason: str | None = None) -> dict:
        data = chat_completion_template(self.model_id, self.message_id)
        data['object'] = 'chat.completion.chunk'
        data['choices'][0]['delta'] = delta
        data['choices'][0]['finish_reason'] = finish_reason
        return {**data, **self.ids}

    def event_chunk(self, event: dict) -> dict:
        """A chunk for a text delta, or an empty delta carrying a tool call or result as output_item."""
        if 'delta' in event:
            return self.chunk(event['delta'])
        return {**self.chunk({}), 'output_item': event['output_item']}


async def _respond(run: _Run):
    try:
        await run.wait()
    except asyncio.CancelledError:
        asyncio.create_task(run.finish_after_disconnect())
        raise
    message, error, error_status = await run.finish()
    if error:
        return JSONResponse(status_code=error_status, content={'detail': error, **run.ids})
    response = chat_completion_message_template(
        run.model_id,
        get_reply_text(message),
        reasoning_content=get_reasoning_text(message.get('output')) or None,
        usage=get_openai_usage(message),
    )
    response['id'] = run.message_id
    if run.include_output:
        response['output'] = get_output_items(message.get('output'))
    return {**response, **run.ids}


def _sse(data) -> str:
    return f'data: {json.dumps(data, ensure_ascii=False)}\n\n'


class _StreamedOutput:
    """What a stream has sent of the turn's output. It goes through the items in order, so the events keep it."""

    TEXT_FIELDS: ClassVar[dict] = {'reasoning': 'reasoning_content', 'message': 'content'}

    def __init__(self, include_items: bool = True):
        self.include_items = include_items  # Whether tool calls and results are sent as output_item.
        self.text = {}  # item id -> text sent
        self.items = set()  # ids of the tool items sent
        self.started = set()  # text fields with text sent
        self.diverged = False

    def events(self, output: list | None, final: bool = False) -> list[dict]:
        """What is new, in order: {'delta': ...} for text, {'output_item': ...} for a tool call or result once complete.

        A live item that isn't ready (a tool call without its result, text that was rewritten, e.g. by a reasoning
        tag closing) holds back what follows it. Once the turn is over (final), rewritten text is skipped.
        """
        events = []
        items = get_output_items(output)
        has_output = {item.get('call_id') for item in items if item['type'] == 'function_call_output'}
        for index, item in enumerate(items):
            key = item.get('id') or str(index)
            last = index == len(items) - 1
            if item['type'] in self.TEXT_FIELDS:
                field, text, sent = self.TEXT_FIELDS[item['type']], _item_text(item), self.text.get(key, '')
                if not text.startswith(sent) or (not sent and not text.strip()):
                    self.diverged = self.diverged or not text.startswith(sent)
                    if last and not final:
                        break
                    continue
                if len(text) > len(sent):
                    new = text[len(sent) :]
                    # Items are joined with a newline, as in the reply that isn't streamed.
                    events.append({'delta': {field: f'\n{new}' if not sent and field in self.started else new}})
                    self.text[key] = text
                    self.started.add(field)
            elif self.include_items and key not in self.items:
                if not final and (
                    (item['type'] == 'function_call' and item.get('call_id') not in has_output)
                    or item.get('status') == 'in_progress'
                ):
                    break
                events.append({'output_item': item})
                self.items.add(key)
        return _merge_deltas(events)

    def final_events(self, message: dict) -> list[dict]:
        """What is left to send of the saved reply."""
        events = self.events(message.get('output'), final=True)
        if 'content' not in self.started and isinstance(message.get('content'), str) and message['content']:
            events.append({'delta': {'content': message['content']}})  # A reply saved without output items.
        return events


def _merge_deltas(events: list[dict]) -> list[dict]:
    merged = []
    for event in events:
        if merged and 'delta' in event and 'delta' in merged[-1]:
            delta = merged[-1]['delta']
            for field, text in event['delta'].items():
                delta[field] = delta.get(field, '') + text
        else:
            merged.append(event)
    return merged


def _stream_end(run: _Run, sent: _StreamedOutput, message: dict, error: str | None, include_usage: bool) -> list[str]:
    """The last events of a stream: what is left of the reply, the stop chunk, usage, or the error."""
    if error:
        return [_sse({'error': {'message': error, 'type': 'chat_run_error'}, **run.ids}), 'data: [DONE]\n\n']
    lines = [_sse(run.event_chunk(event)) for event in sent.final_events(message)]
    if sent.diverged:
        log.warning('Streamed reply for message %s differs from the saved reply', run.message_id)
    lines.append(_sse(run.chunk({}, 'stop')))
    usage = get_openai_usage(message)
    if include_usage and usage:
        lines.append(_sse({**run.chunk({}), 'choices': [], 'usage': usage}))
    return [*lines, 'data: [DONE]\n\n']


async def _stream(run: _Run, include_usage: bool):
    finished = False
    try:
        yield _sse(run.chunk({'role': 'assistant', 'content': ''}))
        sent = _StreamedOutput(include_items=run.include_output)
        last_write = time.monotonic()
        while run.running():
            await run.wait(STREAM_POLL_INTERVAL)
            events = sent.events(await _get_live_output(run.request, run.chat_id, run.message_id))
            for event in events:
                yield _sse(run.event_chunk(event))
            if events:
                last_write = time.monotonic()
            elif time.monotonic() - last_write > STREAM_KEEPALIVE_INTERVAL:
                yield ': keepalive\n\n'
                last_write = time.monotonic()

        message, error, _ = await run.finish()
        finished = True
        for line in _stream_end(run, sent, message, error, include_usage):
            yield line
    finally:
        if not finished:
            asyncio.create_task(run.finish_after_disconnect())


async def apply_model_defaults(request: Request, form_data: dict, model_id: str) -> dict:
    """The request with the model's tools, default filters, default features and machine, unless the client set them.

    The chat UI adds these to every message and the pipeline does not read them from the model, so this fills them
    in the way automations and channels do (admin Model Defaults included). Access and permissions are still checked
    downstream.
    """
    from open_webui.utils.automations import _resolve_model_defaults

    defaults = await _resolve_model_defaults(request.app, model_id)
    if 'terminal_id' in form_data:  # Former name of machine_id.
        defaults.pop('machine_id', None)
    return {**defaults, **form_data}


async def apply_memory_preference(form_data: dict, user) -> dict:
    """Turn memory on when the user has it on in the chat UI, unless the request says otherwise."""
    features = form_data.get('features') or {}
    if 'memory' in features:
        return form_data
    ui_settings = (user.settings.ui or {}) if getattr(user, 'settings', None) else {}
    memory = ui_settings.get('memory')
    if memory is None:
        memory = ((await Config.get('ui.default_interface_settings')) or {}).get('memory')
    if memory is None:
        memory = await Config.get('memories.enable')
    return {**form_data, 'features': {**features, 'memory': True}} if memory else form_data


def _ui_settings(user) -> dict:
    settings = getattr(user, 'settings', None)
    ui = getattr(settings, 'ui', None) if settings is not None else None
    return ui if isinstance(ui, dict) else {}


def _or_default(value, default):
    return default if value is None else value


def apply_chat_settings(form_data: dict, system_messages: list, chat_params: dict, user) -> tuple[dict, list]:
    """The request with what the chat UI adds to every message: the user's settings and the chat's own.

    Params: the user's settings, then the chat's (Chat Controls), then the request's. System prompt: the request's
    system messages, else the chat's, else the user's own (Settings > General).
    """
    ui = _ui_settings(user)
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


def prompt_variables(request: Request, user, client_variables: dict | None) -> dict:
    """The prompt variables the chat UI sends, computed for the user's time zone; the client's own win."""
    try:
        zone = ZoneInfo(user.timezone) if getattr(user, 'timezone', None) else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    now = dt.datetime.now(zone) if zone else dt.datetime.now().astimezone()
    location = (getattr(user, 'info', None) or {}).get('location') if _ui_settings(user).get('userLocation') else None
    language = (request.headers.get('accept-language') or '').split(',')[0].split(';')[0].strip()
    date, clock = now.strftime('%Y-%m-%d'), now.strftime('%H:%M:%S')
    variables = {
        '{{USER_NAME}}': user.name,
        '{{USER_EMAIL}}': getattr(user, 'email', None) or 'Unknown',
        '{{USER_LOCATION}}': location or 'Unknown',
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


def background_tasks(form_data: dict, user, new_chat: bool, retention: str) -> dict:
    """The title, tags and follow-ups the chat UI asks for, from the user's settings, unless the client chose."""
    if isinstance(form_data.get('background_tasks'), dict):
        tasks = dict(form_data['background_tasks'])
    elif retention == 'delete':
        return {}  # Nobody will see them.
    else:
        ui = _ui_settings(user)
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
    """The title this route gives a new chat; None leaves it to Open WebUI. A continued chat keeps its title.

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


def _validate_request(form_data: dict) -> tuple[str, str]:
    model_id = form_data.get('model')
    if not model_id or not isinstance(model_id, str):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'model is required.')
    if form_data.get('tools') or form_data.get('tool_choice'):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            'Client-side tools are not supported here: pass tool_ids to use Open WebUI tools.',
        )
    retention = form_data.get('chat_retention') or 'keep'
    if retention not in CHAT_RETENTION_MODES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f'chat_retention must be one of: {", ".join(CHAT_RETENTION_MODES)}.'
        )
    return model_id, retention


# --- The pipe ---


def _internal_request(request: Request) -> Request:
    """A request of its own for the inner turn, so it doesn't change the state of the request calling the pipe."""
    scope = {**request.scope, 'state': dict(request.scope.get('state') or {})}
    return Request(scope, request.receive)


async def run_turn(request: Request, form_data: dict, user):
    """Run a request as a saved chat turn, and answer once the turn is done (as the fork's runs route)."""
    model_id, retention = _validate_request(form_data)
    if not request.app.state.MODELS:
        await get_all_models(request, user=user)
    form_data = await apply_model_defaults(request, form_data, model_id)
    form_data = await apply_memory_preference(form_data, user)
    system_messages, history = build_chat_messages(form_data.get('messages'), model_id, user)
    *earlier_turns, user_message = history
    new_chat = not form_data.get('chat_id')
    tasks = background_tasks(form_data, user, new_chat, retention)
    title = chat_title(form_data, tasks, new_chat)
    if title:
        tasks.pop('title_generation', None)
    # Held from the "is a reply still running?" check until the run is registered, so two requests continuing the
    # same chat at once can't both start a reply.
    chat_lock = _lock(request, 'chat', form_data['chat_id']) if form_data.get('chat_id') else _NoLock()
    async with chat_lock:
        target = await _prepare_chat(request, form_data, user, model_id, retention, earlier_turns, title)
        chat_id, created_chat_id, parent_id = target.chat_id, target.created_chat_id, target.parent_id
        form_data, system_messages = apply_chat_settings(form_data, system_messages, target.params, user)

        user_message['parentId'] = parent_id
        user_message.pop('childrenIds', None)
        files = [*(user_message.pop('files', None) or []), *(form_data.get('files') or [])]
        if files:
            user_message['files'] = files

        assistant_message_id = str(uuid4())
        payload = {key: value for key, value in form_data.items() if key not in RESERVED_FIELDS}
        payload.update(
            {
                'model': model_id,
                'messages': [*system_messages, {'role': 'user', 'content': user_message['content']}],
                'stream': True,
                'id': assistant_message_id,
                'parent_id': parent_id,
                'user_message': user_message,
                'session_id': f'pipe:{uuid4().hex}',
                'folder_id': target.folder_id,
                'variables': prompt_variables(request, user, form_data.get('variables')),
                'background_tasks': tasks,
                **({'chat_id': chat_id} if chat_id else {}),
            }
        )

        try:
            result = await request.app.state.CHAT_COMPLETION_HANDLER(request, payload, user)
        except Exception:
            if created_chat_id and retention == 'delete':
                await apply_chat_retention(request, created_chat_id, retention, user)
            raise
    if isinstance(result, dict) and result.get('queued'):
        raise HTTPException(status.HTTP_409_CONFLICT, 'A reply is still running in this chat: the message was queued.')
    if not isinstance(result, dict) or not result.get('chat_id'):
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, 'The chat run did not start.')
    if title and not created_chat_id:
        await Chats.update_chat_title_by_id(result['chat_id'], title)

    run_ids = result.get('run_ids') or []
    run = _Run(
        request=request,
        user=user,
        model_id=model_id,
        retention=retention,
        chat_id=result['chat_id'],
        message_id=assistant_message_id,
        run_id=run_ids[0] if run_ids else None,
        include_output=form_data.get('include_output') is True,
    )
    if form_data.get('stream') is not True:
        return await _respond(run)
    include_usage = bool((form_data.get('stream_options') or {}).get('include_usage'))
    return StreamingResponse(_stream(run, include_usage), media_type='text/event-stream')


class Pipe:
    class Valves(BaseModel):
        MODEL_IDS: str = Field(
            default='',
            description='Comma-separated models to offer (empty: every workspace model). Users still need access.',
        )
        NAME_PREFIX: str = Field(default='UI parity: ', description="Prefix of the offered models' names.")

    def __init__(self):
        self.type = 'manifold'
        self.valves = self.Valves()

    async def pipes(self) -> list[dict]:
        """The models offered: workspace models (read from the database, so a new one shows at the next refresh of
        the model list), or those named in MODEL_IDS."""
        from open_webui.main import app
        from open_webui.models.models import Models

        wanted = [m.strip() for m in self.valves.MODEL_IDS.split(',') if m.strip()]
        names = {m.id: m.name for m in await Models.get_all_models() if m.is_active}
        if wanted:
            loaded = getattr(app.state, 'MODELS', None) or {}
            names = {m: names.get(m) or (loaded.get(m) or {}).get('name') or m for m in wanted}
        else:
            workspace = {m.id for m in await Models.get_all_models() if m.base_model_id and m.is_active}
            names = {m: name for m, name in names.items() if m in workspace}
        prefix = f'{self.id}.' if getattr(self, 'id', None) else 'ui_parity.'
        # Not our own models, which would run a pipe inside a pipe.
        return [
            {'id': m, 'name': f'{self.valves.NAME_PREFIX}{name}'}
            for m, name in names.items()
            if not m.startswith(prefix)
        ]

    async def pipe(self, body: dict, __user__: dict, __request__: Request, __metadata__: dict | None = None):
        metadata = __metadata__ or {}
        form_data = dict(body)
        form_data['model'] = body['model'].split('.', 1)[1]
        form_data.pop('metadata', None)
        # The fields Open WebUI took out of the body before the pipe.
        if form_data.get('run_chat_id'):
            form_data['chat_id'] = form_data.pop('run_chat_id')
        if isinstance(form_data.get('run_background_tasks'), dict):
            form_data['background_tasks'] = form_data.pop('run_background_tasks')
        # Open WebUI keeps these in the metadata, and takes most of them out of the body, before calling a pipe.
        for key in ('folder_id', 'filter_ids', 'tool_ids', 'files', 'features', 'variables'):
            if metadata.get(key) is not None and key not in form_data:
                form_data[key] = metadata[key]
        # Tools offered to this pipe's own model are not for the target model.
        form_data.pop('tools', None)
        form_data.pop('tool_choice', None)

        user = await Users.get_user_by_id(__user__['id'])
        try:
            response = await run_turn(_internal_request(__request__), form_data, user)
        except HTTPException as e:
            response = JSONResponse(status_code=e.status_code, content={'detail': e.detail})
        if isinstance(response, JSONResponse):
            # Open WebUI turns a pipe's JSONResponse into an empty 200. Without streaming it passes a
            # StreamingResponse through as is, status included: send the error as a one-chunk JSON body. With
            # streaming it always answers 200 and relays the body: send an SSE error event, as OpenAI does.
            if form_data.get('stream') is True:
                detail = json.loads(response.body).get('detail')
                error = {'error': {'message': str(detail), 'code': response.status_code, 'detail': detail}}
                return StreamingResponse(iter([f'data: {json.dumps(error)}\n\n']), media_type='text/event-stream')
            return StreamingResponse(
                iter([response.body]), status_code=response.status_code, media_type='application/json'
            )
        return response
