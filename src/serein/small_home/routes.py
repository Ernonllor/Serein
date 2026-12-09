from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
import time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from .store import ChatStore, SESSION_SECONDS, reject
from .stream import ChatStream, Generation


PREFIX = '/api/small-home/chat'
COOKIE = 'serein_small_home'
MUTATIONS = {'POST', 'PATCH', 'DELETE'}
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Text = Annotated[str, StringConstraints(min_length=1, max_length=16000)]
Limit = Annotated[int, Query(ge=1, le=100)]


class Payload(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Login(Payload):
    username: str = Field(max_length=120)
    password: str = Field(max_length=1024, repr=False)


class NewWindow(Payload):
    title: Title = '新窗口'


class Rename(Payload):
    title: Title


class Send(Payload):
    clientRequestId: Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_.:-]{1,128}$')]
    text: Text
    userParts: list[Text] | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=200)
    memory: StrictBool = True

    @model_validator(mode='after')
    def text_matches_parts(self):
        if not self.text.strip() or self.userParts is not None and '\n'.join(self.userParts) != self.text:
            raise ValueError('Invalid message text or parts')
        return self


def digest(value):
    return sha256(value.encode()).hexdigest()


def small_home_routes(config, execute, models):
    store = ChatStore(config.database)
    expected_password = digest(config.password())
    expected_user = digest(config.username)
    active = {}
    failures = []

    class PrivateRoute(APIRoute):
        def get_route_handler(self):
            handle = super().get_route_handler()

            async def private(request):
                if request.method in MUTATIONS and request.headers.get('origin') != config.origin:
                    return JSONResponse({'detail': {'code': 'origin_not_allowed'}}, 403,
                                        headers={'Cache-Control': 'no-store'})
                try:
                    response = await handle(request)
                except RequestValidationError:
                    # Never echo invalid input (in particular the login body).
                    response = JSONResponse({'detail': {'code': 'invalid_request'}}, 422)
                except HTTPException as exc:
                    response = JSONResponse({'detail': exc.detail}, exc.status_code, headers=exc.headers)
                response.headers['Cache-Control'] = 'no-store'
                return response
            return private

    router = APIRouter(prefix=PREFIX, route_class=PrivateRoute)

    def session(request: Request):
        value = request.cookies.get(COOKIE, '')
        if not value or len(value) > 128:
            reject(401, 'login_required')
        session_id = digest(expected_password + ':' + value)
        if not store.authorized(session_id):
            reject(401, 'login_required')
        return session_id

    authenticated = [Depends(session)]

    @router.post('/login')
    async def login(payload: Login, response: Response):
        clock = time.monotonic()
        failures[:] = [stamp for stamp in failures if stamp > clock - 60]
        if len(failures) >= 8:
            reject(429, 'login_throttled')
        valid_user = compare_digest(digest(payload.username), expected_user)
        valid_password = compare_digest(digest(payload.password), expected_password)
        if not (valid_user and valid_password):
            failures.append(clock)
            reject(401, 'invalid_credentials')
        failures.clear()
        value = token_urlsafe(32)
        store.create_session(digest(expected_password + ':' + value))
        response.set_cookie(COOKIE, value, max_age=SESSION_SECONDS, httponly=True,
                            secure=config.origin.startswith('https://'), samesite='strict', path=PREFIX)
        return {'authenticated': True, 'username': config.username}

    @router.get('/session', dependencies=authenticated)
    def login_status():
        return {'authenticated': True, 'username': config.username}

    @router.get('/models', dependencies=authenticated)
    def list_models():
        available = {row['id'] for row in models()['data']}
        if config.default_model not in available:
            reject(503, 'default_model_unavailable')
        return {'object': 'list', 'defaultModel': config.default_model,
                'data': [{'id': item, 'object': 'model'} for item in config.models if item in available]}

    @router.get('/windows', dependencies=authenticated)
    def windows(deleted: bool = False, cursor: Annotated[str | None, Query(max_length=70)] = None, limit: Limit = 30):
        boundary = None
        if cursor is not None:
            try:
                stamp, window_id = cursor.split(':', 1)
                boundary = int(stamp), UUID(window_id).hex
                if not 0 <= boundary[0] < 2**63:
                    raise ValueError
            except ValueError:
                reject(400, 'invalid_cursor')
        return store.windows(deleted, boundary, limit)

    @router.post('/windows', status_code=201, dependencies=authenticated)
    def create_window(payload: NewWindow):
        return store.create_window(payload.title)

    @router.patch('/windows/{window_id}', dependencies=authenticated)
    def rename(window_id: UUID, payload: Rename):
        return store.change_window(window_id.hex, 'rename', payload.title)

    @router.delete('/windows/{window_id}', status_code=204, dependencies=authenticated)
    def delete(window_id: UUID):
        store.change_window(window_id.hex, 'delete')
        return Response(status_code=204)

    @router.post('/windows/{window_id}/restore', dependencies=authenticated)
    def restore(window_id: UUID):
        return store.change_window(window_id.hex, 'restore')

    @router.get('/windows/{window_id}/turns', dependencies=authenticated)
    def history(window_id: UUID, before: Annotated[int, Query(ge=1, le=2**63-1)] = 2**63-1,
                limit: Limit = 30):
        return store.history(window_id.hex, before, limit)

    @router.post('/windows/{window_id}/turns')
    async def send(window_id: UUID, payload: Send, owner: Annotated[str, Depends(session)]):
        model = payload.model or config.default_model
        if model not in config.models:
            reject(400, 'model_not_allowed')
        turn, history = store.begin_turn(window_id.hex, payload, model)
        if history is None:
            return JSONResponse({'duplicate': True, 'turn': turn})
        messages = [{'role': 'system', 'content': config.prompt}] if config.prompt else []
        for row in history:
            messages.extend([{'role': 'user', 'content': row['user']},
                             {'role': 'assistant', 'content': row['assistant']}])
        messages.append({'role': 'user', 'content': payload.text, 'id': turn['id']})
        body = {'stream': True, 'model': model, 'messages': messages,
                'serein': {'window_id': 'small-home:' + window_id.hex, 'memory': payload.memory}}
        generation = Generation(store, turn, owner)
        active[turn['id']] = generation
        return ChatStream(generation, active, execute, body)

    @router.post('/windows/{window_id}/turns/{turn_id}/stop', status_code=202)
    async def stop(window_id: UUID, turn_id: UUID, owner: Annotated[str, Depends(session)]):
        generation = active.get(turn_id.hex)
        if generation is None or generation.turn['windowId'] != window_id.hex or generation.session != owner:
            reject(404, 'generation_not_found')
        if generation.status in {'done', 'failed'}:
            reject(409, 'generation_finished')
        generation.stop()
        return {'turnId': turn_id.hex, 'status': 'stopping'}

    return router
