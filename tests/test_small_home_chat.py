import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from serein.api.http import create_app
from serein.bootstrap import initialize
from serein.config import load_settings
from serein.small_home import store
from test_public_settings import configure


PREFIX = '/api/small-home/chat'
ORIGIN = 'https://home.example.test'
PASSWORD = 'synthetic-home-password'
KEY = 'synthetic-gateway-key'
MODEL_KEY = 'synthetic-provider-secret'
MODEL = '127.0.0.1/Local Model'
ALTERNATE = '127.0.0.1/Second Model'


def delta(text):
    return ('data: ' + json.dumps({'choices': [{'delta': {'content': text}}]}) + '\n\n').encode()


class Upstream(httpx.AsyncByteStream):
    def __init__(self, lines, *, hold=False):
        self.lines = lines
        self.hold = hold
        self.entered = threading.Event()
        self.closed = threading.Event()

    async def __aiter__(self):
        for line in self.lines:
            yield line
        if self.hold:
            self.entered.set()
            await asyncio.wait_for(asyncio.Event().wait(), timeout=12)

    async def aclose(self):
        self.closed.set()


@pytest.fixture
def home(tmp_path, monkeypatch):
    config = tmp_path / 'config.toml'
    config.write_text(f"""
[storage]
database = "memory.db"
index = "index.db"
[runtime]
writable = true
[small_home]
database = "home.db"
origin = "{ORIGIN}"
username = "home-owner"
password_env = "TEST_SMALL_HOME_PASSWORD"
default_model = "{MODEL}"
models = ["{MODEL}", "{ALTERNATE}", "not-configured"]
prompt = "Synthetic house prompt"
""", encoding='utf-8')
    monkeypatch.setenv('TEST_SMALL_HOME_PASSWORD', PASSWORD)
    settings = load_settings(config)
    assert settings.small_home.database == tmp_path / 'home.db'
    initialize(settings)
    app = create_app(settings, token=KEY, live=True)
    admin = TestClient(app, headers={'Authorization': f'Bearer {KEY}'})
    configure(admin).raise_for_status()
    admin.patch('/v1/settings', json={
        'models': [
            {'id': model_id, 'label': label, 'model': provider_id, 'base_url': 'http://127.0.0.1:9999/v1',
             'api_key': MODEL_KEY, 'prompt_cache': 'openai'}
            for model_id, label, provider_id in (
                ('model-a', 'Local Model', 'synthetic-model'),
                ('model-b', 'Second Model', 'alternate-model'),
            )
        ]
    }).raise_for_status()
    admin.close()
    client = TestClient(app, base_url=ORIGIN, headers={'Origin': ORIGIN})
    sent, streams = [], []

    async def model_send(self, request, *, stream=False, **options):
        assert str(request.url) == 'http://127.0.0.1:9999/v1/chat/completions'
        assert stream and request.headers['authorization'] == f'Bearer {MODEL_KEY}'
        sent.append(json.loads(request.content))
        output = streams.pop(0) if streams else Upstream([delta('答案'), b'data: [DONE]\n\n'])
        return httpx.Response(200, request=request, stream=output)

    monkeypatch.setattr(httpx.AsyncClient, 'send', model_send)
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda _: True)
    monkeypatch.setattr('serein.application.Services.recall', lambda *a, **k: {
        'status': 'matched', 'context': 'synthetic recalled fact', 'selected_refs': ['scene:sample'], 'cards': []
    })
    yield client, settings, sent, streams
    client.close()


def login(client):
    response = client.post(PREFIX + '/login', json={'username': 'home-owner', 'password': PASSWORD})
    assert response.status_code == 200, response.text
    return response


def new_window(client, name='一号窗口'):
    response = client.post(PREFIX + '/windows', json={'title': name})
    assert response.status_code == 201, response.text
    return PREFIX + '/windows/' + response.json()['id']


def test_auth_origin_cookie_and_models(home, caplog):
    client, settings, sent, streams = home
    for path in ('/session', '/models', '/windows'):
        assert client.get(PREFIX + path).status_code == 401
    assert client.get(PREFIX + '/session', headers={'Authorization': f'Bearer {KEY}'}).status_code == 401
    wrong = client.post(PREFIX + '/login', json={'username': 'home-owner', 'password': KEY})
    assert wrong.status_code == 401 and KEY not in wrong.text
    bad = client.post(PREFIX + '/login', json={'username': 'home-owner', 'password': [PASSWORD]})
    assert bad.status_code == 422 and PASSWORD not in bad.text
    response = login(client)
    cookie = response.headers['set-cookie'].lower()
    assert all(item in cookie for item in ('httponly', 'secure', 'samesite=strict', 'path=' + PREFIX))
    assert client.get(PREFIX + '/session').json() == {'authenticated': True, 'username': 'home-owner'}
    models = client.get(PREFIX + '/models')
    assert models.status_code == 200 and models.json()['defaultModel'] == MODEL
    assert [row['id'] for row in models.json()['data']] == [MODEL, ALTERNATE]
    assert client.get('/v1/models').status_code == 401
    forbidden = client.post(PREFIX + '/windows', headers={'Origin': 'https://other.test'}, json={})
    assert forbidden.status_code == 403
    assert all(value not in models.text + response.text + caplog.text for value in (KEY, MODEL_KEY, PASSWORD))
    assert not sent


def test_windows_soft_delete_restore_and_expiry(home):
    client, settings, _, _ = home
    login(client)
    path = new_window(client)
    other = new_window(client, '二号窗口')
    first_page = client.get(PREFIX + '/windows', params={'limit': 1}).json()
    second_page = client.get(PREFIX + '/windows', params={'limit': 1, 'cursor': first_page['nextCursor']}).json()
    ids = {page['items'][0]['id'] for page in (first_page, second_page)}
    assert ids == {path.split('/')[-1], other.split('/')[-1]}
    assert client.patch(path, json={'title': '改名'}).json()['title'] == '改名'
    assert client.delete(path).status_code == 204
    assert client.get(path + '/turns').status_code == 404
    assert [row['title'] for row in client.get(PREFIX + '/windows', params={'deleted': True}).json()['items']] == ['改名']
    assert client.post(path + '/restore').json()['deletedAt'] is None
    assert client.get(path + '/turns').json() == {'items': [], 'nextBefore': None}
    assert client.delete(path).status_code == 204
    with sqlite3.connect(settings.small_home.database) as db:
        db.execute('UPDATE windows SET deletedAt=? WHERE id=?',
                   (store.now() - (store.RETENTION_SECONDS + 1) * 1000, path.split('/')[-1]))
    assert client.post(path + '/restore').status_code == 410
    assert client.get(PREFIX + '/windows', params={'deleted': True}).json()['items'] == []
    assert client.post(path + '/restore').status_code == 404


def test_stream_completion_archives_deduplicates_and_pages(home, caplog):
    client, settings, requests, streams = home
    caplog.set_level('INFO')
    login(client)
    path = new_window(client)
    streams.append(Upstream([delta('答案：' + MODEL_KEY[:11]), delta(MODEL_KEY[11:]), b'data: [DONE]\n\n']))
    payload = {'clientRequestId': 'one', 'text': '本轮问题'}
    streamed = client.post(path + '/turns', json=payload)
    assert streamed.status_code == 200 and streamed.headers['content-type'].startswith('text/event-stream')
    assert streamed.text.endswith('data: [DONE]\n\n') and '[redacted]' in streamed.text
    assert MODEL_KEY not in streamed.text and MODEL_KEY not in caplog.text
    assert requests[0]['messages'][0]['content'] == 'Synthetic house prompt'
    assert 'synthetic recalled fact' in requests[0]['messages'][-1]['content']
    assert 'id' not in requests[0]['messages'][-1]
    replay = client.post(path + '/turns', json=payload).json()
    assert replay['duplicate'] and replay['turn']['status'] == 'done' and len(requests) == 1
    assert replay['turn']['id'] == streamed.headers['x-turn-id']
    assert client.post(path + '/turns', json={**payload, 'text': 'different'}).status_code == 409
    assert client.post(path + '/turns', json={**payload, 'model': 'other'}).status_code == 400
    client.post(path + '/turns', json={'clientRequestId': 'two', 'text': '下一轮'}).raise_for_status()
    latest = client.get(path + '/turns', params={'limit': 1}).json()
    older = client.get(path + '/turns', params={'limit': 1, 'before': latest['nextBefore']}).json()
    assert [page['items'][0]['clientRequestId'] for page in (older, latest)] == ['one', 'two']
    other = new_window(client, '独立窗口')
    client.post(other + '/turns', json={
        'clientRequestId': 'one', 'text': '另一个窗口', 'model': ALTERNATE
    }).raise_for_status()
    assert requests[-1]['model'] == 'alternate-model'
    assert len(requests[-1]['messages']) == 2
    assert 'synthetic recalled fact' in requests[-1]['messages'][-1]['content']
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM raw_events WHERE source='serein_chat'").fetchone()[0] == 6
        assert db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='windows'").fetchone()[0] == 0
    client.delete(path).raise_for_status()
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM raw_events WHERE source='serein_chat'").fetchone()[0] == 6


@pytest.mark.parametrize('failure,code', [('exception', 'memory_recall_failed'),
    ('reranker', 'memory_recall_failed'), ('not_ready', 'memory_not_ready')])
def test_memory_failure_requires_explicit_retry(home, monkeypatch, caplog, failure, code):
    client, _, requests, _ = home
    login(client)
    path = new_window(client)

    def recall(*args, **kwargs):
        if failure == 'exception':
            raise ValueError(MODEL_KEY)
        return {'reranker_error': 'provider_failed'}

    monkeypatch.setattr('serein.application.Services.recall', recall)
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda _: failure != 'not_ready')
    data = {'clientRequestId': 'recall', 'text': '记忆召回问题'}
    response = client.post(path + '/turns', json=data)
    assert code in response.text and MODEL_KEY not in response.text + caplog.text
    assert client.get(path + '/turns').json()['items'][0]['status'] == 'failed'
    assert not requests
    assert client.post(path + '/turns', json={**data, 'memory': False}).status_code == 409
    retried = client.post(path + '/turns', json={**data, 'clientRequestId': 'explicit-retry', 'memory': False})
    assert '[DONE]' in retried.text and len(requests) == 1


def test_stop_only_same_session_persists_partial_and_next_context(home):
    client, _, requests, streams = home
    login(client)
    path = new_window(client)
    upstream = Upstream([delta('保留这段')], hold=True)
    streams.append(upstream)
    owner_cookie = client.cookies.get('serein_small_home')
    other = TestClient(client.app, base_url=ORIGIN, headers={'Origin': ORIGIN})
    login(other)
    with client:
        with ThreadPoolExecutor() as executor:
            running = executor.submit(client.post, path + '/turns', json={
                'clientRequestId': 'partial', 'text': '要停止的请求'})
            assert upstream.entered.wait(timeout=5)
            turn = other.get(path + '/turns').json()['items'][0]
            assert turn['status'] == 'streaming' and turn['assistant'] == '保留这段'
            stop_path = path + '/turns/' + turn['id'] + '/stop'
            assert other.post(stop_path).status_code == 404
            assert other.delete(path).status_code == 409
            replay = other.post(path + '/turns', json={'clientRequestId': 'partial', 'text': '要停止的请求'})
            assert replay.json()['duplicate'] and len(requests) == 1
            # Stop in the same ASGI event loop as the real request.
            assert client.cookies.get('serein_small_home') == owner_cookie
            assert client.post(stop_path).status_code == 202
            assert 'stopped' in running.result(timeout=5).text
        assert upstream.closed.wait(timeout=5)
        saved = client.get(path + '/turns').json()['items'][0]
        assert saved['status'] == 'interrupted' and saved['assistant'] == '保留这段'
        client.post(path + '/turns', json={'clientRequestId': 'next', 'text': '继续聊'}).raise_for_status()
        assert {'role': 'assistant', 'content': '保留这段'} in requests[-1]['messages']
    other.close()


def test_disconnect_finishes_interrupted_and_duplicate_survives_restart(home):
    client, settings, requests, streams = home
    login(client)
    path = new_window(client)
    upstream = Upstream([delta('已收到第一段'), delta('断开时的片段')])
    streams.append(upstream)
    payload = {'clientRequestId': 'disconnect', 'text': '打开连接'}

    async def disconnect():
        first_receive = True
        chunks = 0
        scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
                 'method': 'POST', 'scheme': 'https', 'path': path + '/turns', 'query_string': b'',
                 'server': ('home.example.test', 443), 'client': ('127.0.0.1', 12345),
                 'headers': [(b'host', b'home.example.test'), (b'origin', ORIGIN.encode()),
                             (b'content-type', b'application/json'),
                             (b'cookie', f"serein_small_home={client.cookies.get('serein_small_home')}".encode())]}

        async def receive():
            nonlocal first_receive
            if first_receive:
                first_receive = False
                return {'type': 'http.request', 'body': json.dumps(payload).encode()}
            await asyncio.Event().wait()

        async def send(message):
            nonlocal chunks
            if message['type'] == 'http.response.body' and message.get('body'):
                chunks += 1
                if chunks == 2:
                    raise OSError('synthetic client disconnect')
        await client.app(scope, receive, send)

    with pytest.raises(ClientDisconnect):
        asyncio.run(disconnect())
    assert upstream.closed.is_set()
    saved = client.get(path + '/turns').json()['items'][0]
    assert saved['status'] == 'interrupted'
    assert saved['assistant'].startswith('已收到第一段')
    recovered = TestClient(create_app(settings, token=KEY, live=True), base_url=ORIGIN, headers={'Origin': ORIGIN})
    login(recovered)
    with recovered:
        replay = recovered.post(path + '/turns', json=payload)
        assert replay.json()['turn'] == saved and len(requests) == 1
