"""The HTTP service: an OpenAI-compatible endpoint in front of Open WebUI."""

import contextlib
import logging
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import Settings
from .locks import Locks
from .owui import OpenWebUI
from .request import ApiError
from .turn import TurnRunner

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        limits = httpx.Limits(max_connections=max(20, settings.max_concurrent_runs * 4))
        async with httpx.AsyncClient(
            base_url=settings.owui_url,
            timeout=httpx.Timeout(settings.http_timeout, connect=10),
            limits=limits,
            transport=transport,
        ) as http:
            locks = Locks(settings.redis_url)
            app.state.runner = TurnRunner(OpenWebUI(http, settings.cache_ttl), locks, settings)
            try:
                yield
            finally:
                await locks.close()

    app = FastAPI(title='owui-ui-parity-api', lifespan=lifespan)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, e: ApiError):
        return JSONResponse(status_code=e.status, content={'detail': e.detail, **e.extra})

    def auth_headers(request: Request) -> dict:
        """The caller's Open WebUI API key (or token), as Open WebUI expects it."""
        value = request.headers.get('authorization') or ''
        key = value[7:].strip() if value.lower().startswith('bearer ') else ''
        key = key or (request.headers.get('x-api-key') or '').strip()
        if not key:
            raise ApiError(401, 'Send your Open WebUI API key as "Authorization: Bearer <key>".')
        if settings.owui_api_key_header == 'authorization':
            return {'Authorization': f'Bearer {key}'}
        return {settings.owui_api_key_header: key}

    @app.post('/v1/chat/completions')
    @app.post('/chat/completions')
    async def chat_completions(request: Request):
        try:
            form_data = await request.json()
        except ValueError:
            raise ApiError(400, 'The body must be JSON.')
        if not isinstance(form_data, dict):
            raise ApiError(400, 'The body must be a JSON object.')
        auth = auth_headers(request)
        language = (request.headers.get('accept-language') or '').split(',')[0].split(';')[0].strip()
        runner: TurnRunner = request.app.state.runner
        if form_data.get('stream') is True:
            return StreamingResponse(await runner.stream(form_data, auth, language), media_type='text/event-stream')
        return await runner.respond(form_data, auth, language)

    @app.get('/v1/models')
    @app.get('/models')
    async def models(request: Request):
        data = await request.app.state.runner.owui.list_models(auth_headers(request))
        now = int(time.time())
        return {
            'object': 'list',
            'data': [
                {
                    'id': m['id'],
                    'object': 'model',
                    'created': m.get('created') or now,
                    'owned_by': m.get('owned_by') or 'openwebui',
                }
                for m in (data or {}).get('data', [])
                if m.get('id')
            ],
        }

    @app.get('/health')
    async def health():
        return {'status': True}

    return app
