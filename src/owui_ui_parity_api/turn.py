"""Run one chat turn through Open WebUI's REST API, the way the chat UI does, and answer once it is done.

The flow is the one Open WebUI documents for server-side tool calling (create the chat, send the message with a
session, wait for the run, read the reply), plus what the chat UI adds to each message.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from uuid import uuid4

from .config import Settings
from .locks import Locks
from .output import StreamedOutput, completion_message, completion_template, get_openai_usage, pending_tool_calls
from .owui import OpenWebUI
from .request import (
    RESERVED_FIELDS,
    ApiError,
    apply_chat_settings,
    apply_memory_preference,
    apply_model_defaults,
    background_tasks,
    build_chat_messages,
    chat_title,
    folder_path_names,
    last_descendant_id,
    prompt_variables,
    validate_request,
)

log = logging.getLogger(__name__)


@dataclass
class ChatTarget:
    """Where the turn goes: the chat (None: Open WebUI creates it), the chat this service created, the parent."""

    chat_id: str | None = None
    created_chat_id: str | None = None
    parent_id: str | None = None
    folder_id: str | None = None
    params: dict = field(default_factory=dict)  # The chat's own settings (Chat Controls in the UI).

    @property
    def new(self) -> bool:
        return self.chat_id is None or self.created_chat_id is not None


@dataclass
class Turn:
    """A started turn: its chat, its reply and the run producing it."""

    runner: 'TurnRunner'
    auth: dict
    model_id: str
    retention: str
    chat_id: str
    message_id: str
    run_id: str | None
    include_output: bool = False

    @property
    def ids(self) -> dict:
        return {'chat_id': self.chat_id, 'message_id': self.message_id}

    async def running(self) -> bool:
        if not self.run_id:
            return False
        return self.run_id in await self.runner.owui.run_ids(self.auth, self.chat_id)

    async def wait(self, timeout: float):
        """Wait for the run to end, polling Open WebUI. False if it is still running after timeout."""
        deadline = time.monotonic() + timeout
        interval = self.runner.settings.poll_interval
        while await self.running():
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(interval)
            interval = min(interval * 1.5, self.runner.settings.max_poll_interval)
        return True

    async def message(self) -> dict:
        chat = await self.runner.owui.chat(self.auth, self.chat_id) or {}
        return ((((chat.get('chat') or {}).get('history') or {}).get('messages')) or {}).get(self.message_id) or {}

    async def finish(self) -> tuple[dict, str | None, int]:
        """The saved reply, its error and the error's status; then the chat is kept, archived or deleted."""
        message = await self.message()
        pending = pending_tool_calls(message.get('output')) if not message.get('done') else []
        if pending:
            # Nobody is there to approve or answer. Unlike inside Open WebUI, the call can't be closed from outside:
            # it stays in the chat, where it can be approved or answered later.
            if any(call.get('name') == 'ask_user' for call in pending):
                error = 'The model asked the user a question (ask_user), and nobody was there to answer it.'
            else:
                names = ', '.join(sorted({call.get('name') or 'A tool' for call in pending}))
                error = f'{names} needed approval, and nobody was there to give it.'
            reply = (message, error, 409)
        else:
            error = message.get('error')
            if isinstance(error, dict):
                error = error.get('content') or error.get('message') or json.dumps(error)
            if not error and not message.get('done'):
                error = 'The reply did not complete.'
            reply = (message, str(error) if error else None, 502)
        await self.runner.apply_retention(self.auth, self.chat_id, self.retention)
        return reply

    async def finish_after_disconnect(self):
        """The client left early: the run goes on, and the chat is kept, archived or deleted after it."""
        try:
            if self.retention == 'delete':
                await self.runner.owui.cancel_runs(self.auth, self.chat_id)
            await self.wait(self.runner.settings.run_timeout)
            await self.runner.apply_retention(self.auth, self.chat_id, self.retention)
        except Exception:
            log.exception('Failed to finish chat %s after the client left', self.chat_id)

    def chunk(self, delta: dict, finish_reason: str | None = None) -> dict:
        data = completion_template(self.model_id, self.message_id)
        data['object'] = 'chat.completion.chunk'
        data['choices'][0]['delta'] = delta
        data['choices'][0]['finish_reason'] = finish_reason
        return {**data, **self.ids}

    def event_chunk(self, event: dict) -> dict:
        """A chunk for a text delta, or an empty delta carrying a tool call or result as output_item."""
        if 'delta' in event:
            return self.chunk(event['delta'])
        return {**self.chunk({}), 'output_item': event['output_item']}


def _sse(data) -> str:
    return f'data: {json.dumps(data, ensure_ascii=False)}\n\n'


class TurnRunner:
    def __init__(self, owui: OpenWebUI, locks: Locks, settings: Settings):
        self.owui, self.locks, self.settings = owui, locks, settings
        self.slots = asyncio.Semaphore(settings.max_concurrent_runs)
        self.background: set[asyncio.Task] = set()

    def _in_background(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    # Retention
    @staticmethod
    def _can_delete(user: dict) -> bool:  # role is None when unknown: then the permission decides.
        return user.get('role') == 'admin' or bool(((user.get('permissions') or {}).get('chat') or {}).get('delete'))

    def check_retention_allowed(self, retention: str, user: dict, chat_owner_id: str | None):
        if retention == 'keep':
            return
        if chat_owner_id is not None and user.get('id') and chat_owner_id != user['id']:
            raise ApiError(403, 'Only your own chats can be archived or deleted.')
        if retention == 'delete' and not self._can_delete(user):
            raise ApiError(403, 'You do not have permission to delete chats.')

    async def apply_retention(self, auth: dict, chat_id: str, retention: str):
        try:
            if retention == 'delete':
                await self.owui.delete_chat(auth, chat_id)
            elif retention == 'archive':
                await self.owui.archive_chat(auth, chat_id)
        except Exception:
            log.exception('Failed to %s chat %s after a run', retention, chat_id)

    # Folders
    async def _path_folder(self, auth: dict, user: dict, name: str, parent_id: str | None, missing: str | None):
        """One folder of a folder_path. A missing one is created, or refused with the error `missing` when given."""

        def find(folders):
            return next(
                (
                    f
                    for f in folders
                    if (f.get('user_id') == user['id'] or not user.get('id'))
                    and f.get('parent_id') == parent_id
                    and str(f.get('name', '')).lower() == name.lower()
                ),
                None,
            )

        owner = user.get('id') or self.owui.key_of(auth)
        async with self.locks.hold('folder', owner, parent_id, name.lower()):
            folder = find(await self.owui.folders(auth))
            if folder is not None:
                return folder
            if missing:
                raise ApiError(400, missing)
            # Another replica may have created it meanwhile without sharing our lock (no Redis).
            folder = await self.owui.create_folder(auth, name, parent_id) or find(await self.owui.folders(auth))
            if folder is None:
                raise ApiError(500, f'Could not create the folder {name}.')
            return folder

    async def resolve_folder(self, auth: dict, user: dict, form_data: dict, create: bool) -> str | None:
        """The folder named by folder_id and/or folder_path. A folder_path missing folders is created when allowed."""
        folder_id, path = form_data.get('folder_id'), form_data.get('folder_path')
        if folder_id is not None and not await self.owui.folder(auth, folder_id):
            raise ApiError(404, 'Folder not found.')
        if path is None:
            return folder_id
        missing = None
        if folder_id is not None:
            missing = 'folder_id and folder_path name different folders.'
        elif not create:
            missing = 'The chat is not in this folder.'
        parent_id = None
        for name in folder_path_names(path):
            parent_id = (await self._path_folder(auth, user, name, parent_id, missing))['id']
        if folder_id is not None and parent_id != folder_id:
            raise ApiError(400, 'folder_id and folder_path name different folders.')
        return parent_id

    # Chat
    async def prepare_chat(self, auth, user, form_data, model_id, retention, earlier_turns, title=None) -> ChatTarget:
        """The chat the turn runs in: a saved chat to continue, or a new one (in a folder if asked)."""
        chat_id = form_data.get('chat_id') or None
        if chat_id:
            # Continue a saved chat: it already holds the earlier turns, so only the last user message is new.
            chat = await self.owui.chat(auth, chat_id)
            if not chat or not chat.get('write_access', True):
                raise ApiError(404, 'Chat not found.')
            self.check_retention_allowed(retention, user, chat.get('user_id'))
            # A chat stays in its folder, as in the UI: naming another one is a mistake, not a move.
            if (form_data.get('folder_id') or form_data.get('folder_path')) and (
                await self.resolve_folder(auth, user, form_data, create=False) != chat.get('folder_id')
            ):
                raise ApiError(400, 'The chat is not in this folder.')
            body = chat.get('chat') or {}
            messages_map = (body.get('history') or {}).get('messages') or {}
            current_id = chat.get('current_message_id') or (body.get('history') or {}).get('currentId')
            parent_id = last_descendant_id(messages_map, current_id) if current_id in messages_map else None
            # As in the UI, a finished reply can be followed up while its title, tags or follow-ups still generate.
            last = messages_map.get(parent_id) or {}
            replying = last.get('role') != 'assistant' or not last.get('done')
            if parent_id and replying and await self.owui.run_ids(auth, chat_id):
                raise ApiError(409, 'A reply is still running in this chat.')
            params = body.get('params')
            return ChatTarget(
                chat_id, None, parent_id, chat.get('folder_id'), params if isinstance(params, dict) else {}
            )

        self.check_retention_allowed(retention, user, None)
        folder_id = await self.resolve_folder(auth, user, form_data, create=True)
        if not earlier_turns:
            # A single message: Open WebUI creates the chat, as for a new chat in the UI.
            return ChatTarget(folder_id=folder_id)

        # A conversation the client kept itself: save its earlier turns as a new chat, then continue it.
        chat = await self.owui.new_chat(
            auth,
            {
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
            folder_id,
        )
        return ChatTarget(chat['id'], chat['id'], earlier_turns[-1]['id'], folder_id)

    # The turn
    async def start(self, form_data: dict, auth: dict, language: str = '') -> tuple[Turn, dict]:
        model_id, retention = validate_request(form_data)
        user = await self.owui.user(auth)
        model, config, user_settings = await asyncio.gather(
            self.owui.model(auth, model_id), self.owui.config(auth), self.owui.user_settings(auth)
        )
        ui = user_settings.get('ui') if isinstance(user_settings.get('ui'), dict) else {}
        timezone = user.get('timezone') or self.settings.timezone
        form_data = apply_model_defaults(form_data, model, config.get('features') or {})
        form_data = apply_memory_preference(form_data, ui, config)
        system_messages, history = build_chat_messages(form_data.get('messages'), model_id, user)
        *earlier_turns, user_message = history
        new_chat = not form_data.get('chat_id')
        tasks = background_tasks(form_data, ui, new_chat, retention)
        title = chat_title(form_data, tasks, new_chat)
        if title:
            tasks.pop('title_generation', None)

        chat_lock = self.locks.hold('chat', form_data.get('chat_id')) if form_data.get('chat_id') else None
        async with chat_lock or _nothing():
            target = await self.prepare_chat(auth, user, form_data, model_id, retention, earlier_turns, title)
            form_data, system_messages = apply_chat_settings(form_data, system_messages, target.params, ui)

            user_message['parentId'] = target.parent_id
            user_message.pop('childrenIds', None)
            files = [*(user_message.pop('files', None) or []), *(form_data.get('files') or [])]
            if files:
                user_message['files'] = files

            message_id = str(uuid4())
            payload = {key: value for key, value in form_data.items() if key not in RESERVED_FIELDS}
            payload.update(
                {
                    'model': model_id,
                    'messages': [*system_messages, {'role': 'user', 'content': user_message['content']}],
                    # Streaming keeps the live reply readable while the turn runs.
                    'stream': True,
                    'id': message_id,
                    'parent_id': target.parent_id,
                    'user_message': user_message,
                    # No browser is behind this session: client-side calls fail at once instead of waiting.
                    'session_id': f'proxy:{uuid4().hex}',
                    'folder_id': target.folder_id,
                    'variables': prompt_variables(user, ui, language, timezone, form_data.get('variables')),
                    'background_tasks': tasks,
                    **({'chat_id': target.chat_id} if target.chat_id else {}),
                }
            )
            try:
                result = await self.owui.complete(auth, payload)
            except Exception:
                if target.created_chat_id and retention == 'delete':
                    await self.apply_retention(auth, target.created_chat_id, retention)
                raise
        if not isinstance(result, dict) or not result.get('chat_id'):
            raise ApiError(500, 'The chat run did not start.')
        if result.get('queued'):
            raise ApiError(
                409, 'A reply is still running in this chat: the message was queued.', chat_id=result['chat_id']
            )
        if title and not target.created_chat_id:
            await self.owui.set_chat_title(auth, result['chat_id'], title)

        run_ids = result.get('run_ids') or []
        turn = Turn(
            runner=self,
            auth=auth,
            model_id=model_id,
            retention=retention,
            chat_id=result['chat_id'],
            message_id=message_id,
            run_id=run_ids[0] if run_ids else None,
            include_output=form_data.get('include_output') is True,
        )
        return turn, form_data

    def _take_slot(self):
        if self.slots.locked():
            raise ApiError(429, 'Too many runs at once, try again shortly.')

    async def respond(self, form_data: dict, auth: dict, language: str = '') -> dict:
        self._take_slot()
        async with self.slots:
            turn, _ = await self.start(form_data, auth, language)
            try:
                finished = await turn.wait(self.settings.run_timeout)
            except asyncio.CancelledError:
                self._in_background(turn.finish_after_disconnect())
                raise
            if not finished:
                await self.owui.cancel_runs(auth, turn.chat_id)
                await self.apply_retention(auth, turn.chat_id, turn.retention)
                raise ApiError(504, 'The reply took too long and was stopped.', **turn.ids)
            message, error, error_status = await turn.finish()
        if error:
            raise ApiError(error_status, error, **turn.ids)
        return {**completion_message(turn.model_id, turn.message_id, message, turn.include_output), **turn.ids}

    async def stream(self, form_data: dict, auth: dict, language: str = '') -> AsyncIterator[str]:
        """Start the turn (errors are raised before any byte is sent), then the SSE stream."""
        self._take_slot()
        await self.slots.acquire()
        try:
            turn, form_data = await self.start(form_data, auth, language)
        except BaseException:
            self.slots.release()
            raise
        include_usage = bool((form_data.get('stream_options') or {}).get('include_usage'))
        return self._stream(turn, include_usage)

    async def _stream(self, turn: Turn, include_usage: bool):
        finished = False
        try:
            yield _sse(turn.chunk({'role': 'assistant', 'content': ''}))
            sent = StreamedOutput(include_items=turn.include_output)
            last_write = started = time.monotonic()
            while await turn.running():
                if time.monotonic() - started > self.settings.run_timeout:
                    await self.owui.cancel_runs(turn.auth, turn.chat_id)
                    break
                await asyncio.sleep(self.settings.stream_poll_interval)
                events = sent.events((await turn.message()).get('output'))
                for event in events:
                    yield _sse(turn.event_chunk(event))
                if events:
                    last_write = time.monotonic()
                elif time.monotonic() - last_write > self.settings.keepalive_interval:
                    yield ': keepalive\n\n'
                    last_write = time.monotonic()

            message, error, _ = await turn.finish()
            finished = True
            if error:
                yield _sse({'error': {'message': error, 'type': 'chat_run_error'}, **turn.ids})
            else:
                for event in sent.final_events(message):
                    yield _sse(turn.event_chunk(event))
                if sent.diverged:
                    log.warning('Streamed reply for message %s differs from the saved reply', turn.message_id)
                yield _sse(turn.chunk({}, 'stop'))
                usage = get_openai_usage(message)
                if include_usage and usage:
                    yield _sse({**turn.chunk({}), 'choices': [], 'usage': usage})
            yield 'data: [DONE]\n\n'
        finally:
            self.slots.release()
            if not finished:
                self._in_background(turn.finish_after_disconnect())


class _nothing:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False
