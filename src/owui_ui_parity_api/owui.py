"""Open WebUI's REST API, called with the client's own credentials, so Open WebUI checks every permission itself."""

import hashlib
import time

import httpx

from .request import ApiError


class TTLCache:
    def __init__(self, ttl: float):
        self.ttl, self.items = ttl, {}

    def get(self, key):
        hit = self.items.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        self.items.pop(key, None)
        return None

    def set(self, key, value):
        if len(self.items) > 10_000:
            self.items.clear()
        self.items[key] = (time.monotonic() + self.ttl, value)
        return value


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text or response.reason_phrase
    if isinstance(body, dict):
        detail = body.get('detail') or body.get('error') or body
        if isinstance(detail, dict):
            detail = detail.get('message') or str(detail)
        return str(detail)
    return str(body)


class OpenWebUI:
    """One client per service; each call carries the caller's auth headers."""

    def __init__(self, http: httpx.AsyncClient, cache_ttl: float = 60):
        self.http = http
        self.users = TTLCache(cache_ttl)
        self.configs = TTLCache(cache_ttl)
        self.models = TTLCache(min(cache_ttl, 30))

    async def call(self, method: str, path: str, auth: dict, json=None, ok=(200,)):
        try:
            response = await self.http.request(method, path, headers=auth, json=json)
        except httpx.HTTPError as e:
            raise ApiError(502, f'Open WebUI is unreachable: {e.__class__.__name__}.') from e
        if response.status_code not in ok:
            raise ApiError(response.status_code, _detail(response))
        return response.json() if response.content else None

    @staticmethod
    def key_of(auth: dict) -> str:
        return hashlib.sha256(repr(sorted(auth.items())).encode()).hexdigest()

    async def user(self, auth: dict) -> dict:
        """Who the credentials belong to (also checks them), with their permissions.

        /api/v1/auths/ only answers browser sessions, so the user comes from /api/v1/users/user/status, which gives
        the whole profile (settings, time zone). When an admin turned user status off, only the permissions are
        known: the checks that need the user's id are then left to Open WebUI.
        """
        key = self.key_of(auth)
        cached = self.users.get(key)
        if cached:
            return cached
        permissions = await self.call('GET', '/api/v1/users/permissions', auth) or {}
        try:
            user = await self.call('GET', '/api/v1/users/user/status', auth) or {}
        except ApiError as e:
            if e.status != 403:
                raise
            user = {'id': None, 'name': None, 'role': None}
        return self.users.set(key, {**user, 'permissions': permissions})

    async def config(self, auth: dict) -> dict:
        key = self.key_of(auth)
        return self.configs.get(key) or self.configs.set(key, await self.call('GET', '/api/config', auth))

    async def user_settings(self, auth: dict) -> dict:
        return await self.call('GET', '/api/v1/users/user/settings', auth) or {}

    async def model(self, auth: dict, model_id: str) -> dict:
        """The model as the chat UI sees it (with its info.meta), reloading the list once if it isn't there."""
        key = self.key_of(auth)
        for fresh in (False, True):
            models = None if fresh else self.models.get(key)
            if models is None:
                data = await self.call('GET', '/api/models', auth)
                models = self.models.set(key, {m['id']: m for m in (data or {}).get('data', []) if 'id' in m})
            if model_id in models:
                return models[model_id]
        raise ApiError(404, 'Model not found.')

    async def list_models(self, auth: dict) -> dict:
        return await self.call('GET', '/api/models', auth)

    # Chats
    async def chat(self, auth: dict, chat_id: str) -> dict | None:
        try:
            return await self.call('GET', f'/api/v1/chats/{chat_id}', auth)
        except ApiError as e:
            if e.status in (401, 403, 404):
                return None
            raise

    async def new_chat(self, auth: dict, chat: dict, folder_id: str | None) -> dict:
        return await self.call('POST', '/api/v1/chats/new', auth, {'chat': chat, 'folder_id': folder_id})

    async def set_chat_title(self, auth: dict, chat_id: str, title: str):
        await self.call('POST', f'/api/v1/chats/{chat_id}', auth, {'chat': {'title': title}})

    async def run_ids(self, auth: dict, chat_id: str) -> list[str]:
        data = await self.call('GET', f'/api/v1/chats/{chat_id}/runs', auth)
        return list((data or {}).get('run_ids') or [])

    async def cancel_runs(self, auth: dict, chat_id: str):
        await self.call('POST', f'/api/v1/chats/{chat_id}/runs/cancel', auth)

    async def archive_chat(self, auth: dict, chat_id: str):
        chat = await self.chat(auth, chat_id)
        if chat and not chat.get('archived'):
            await self.call('POST', f'/api/v1/chats/{chat_id}/archive', auth)

    async def delete_chat(self, auth: dict, chat_id: str):
        await self.call('DELETE', f'/api/v1/chats/{chat_id}', auth)

    async def complete(self, auth: dict, payload: dict) -> dict:
        return await self.call('POST', '/api/chat/completions', auth, payload)

    # Folders
    async def folders(self, auth: dict) -> list[dict]:
        return await self.call('GET', '/api/v1/folders/', auth) or []

    async def folder(self, auth: dict, folder_id: str) -> dict | None:
        try:
            return await self.call('GET', f'/api/v1/folders/{folder_id}', auth)
        except ApiError as e:
            if e.status in (401, 403, 404):
                return None
            raise

    async def create_folder(self, auth: dict, name: str, parent_id: str | None) -> dict | None:
        """The new folder, or None if one with this name is already there."""
        try:
            return await self.call('POST', '/api/v1/folders/', auth, {'name': name, 'parent_id': parent_id})
        except ApiError as e:
            if e.status == 400 and 'exists' in e.detail.lower():
                return None
            raise
