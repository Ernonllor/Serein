import asyncio
import json

from anyio import CancelScope
from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import StreamingResponse


def sse(event):
    return ('data: ' + json.dumps(event, ensure_ascii=False) + '\n\n').encode()


class SafeText:
    """Keep possible partial credentials between chunks, including interrupted streams."""

    def __init__(self, secret):
        self.secret = secret or ''
        self.tail = ''

    def push(self, text):
        if not self.secret:
            return text
        text = self.tail + text
        self.tail = ''
        parts = text.split(self.secret)
        last = parts[-1]
        for size in range(min(len(last), len(self.secret) - 1), 0, -1):
            if self.secret.startswith(last[-size:]):
                self.tail = last[-size:]
                parts[-1] = last[:-size]
                break
        return '[redacted]'.join(parts)

    def finish(self):
        return self.tail


class ChatStream(StreamingResponse):
    def __init__(self, generation, active, execute, body):
        background = BackgroundTasks()
        self.generation = generation
        self.active = active
        super().__init__(generation.stream(execute, body, active, background), media_type='text/event-stream',
                         headers={'X-Turn-ID': generation.turn['id'], 'X-Accel-Buffering': 'no'},
                         background=background)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    self.generation.cleanup(self.active)


class Generation:
    def __init__(self, store, turn, session):
        self.store = store
        self.turn = turn
        self.session = session
        self.stopped = False
        self.step = None
        self.assistant = ''
        self.status = 'interrupted'
        self.error = 'client_disconnected'

    def stop(self):
        self.stopped = True
        if self.step is not None:
            self.step.cancel()

    async def run_step(self, function, *args, **kwargs):
        if self.stopped:
            raise asyncio.CancelledError
        self.step = asyncio.create_task(function(*args, **kwargs))
        try:
            return await self.step
        finally:
            self.step = None

    def persist(self):
        self.store.progress(self.turn['id'], self.status, self.assistant, self.error)

    def cleanup(self, active):
        if active.pop(self.turn['id'], None) is not None:
            self.persist()

    async def stream(self, execute, body, active, background):
        upstream = None
        error_event = None
        try:
            self.store.progress(self.turn['id'], 'streaming')
            upstream = await self.run_step(execute, body, background, '', '',
                                           responses=False, small_home=True)
            while True:
                chunk = await self.run_step(anext, upstream.body_iterator)
                data = chunk.removeprefix(b'data: ').strip()
                if data == b'[DONE]':
                    if not self.assistant.strip():
                        self.status, self.error = 'failed', 'empty_response'
                        break
                    self.status, self.error = 'done', None
                    self.persist()
                    yield b'data: [DONE]\n\n'
                    return
                event = json.loads(data)
                if 'error' in event:
                    self.status, self.error = 'failed', 'upstream_error'
                    break
                text = event['choices'][0]['delta']['content']
                if len(self.assistant) + len(text) > 1024 * 1024:
                    self.status, self.error = 'failed', 'response_too_large'
                    break
                self.assistant += text
                self.store.progress(self.turn['id'], 'streaming', self.assistant)
                yield chunk
        except asyncio.CancelledError:
            if not self.stopped:
                raise
            self.error = 'stopped'
        except HTTPException as exc:
            code = exc.detail.get('code') if isinstance(exc.detail, dict) else None
            self.status = 'failed'
            self.error = code if code in {'memory_not_ready', 'memory_recall_failed'} else 'upstream_error'
        except (GeneratorExit, OSError):
            raise
        except Exception:
            self.status, self.error = 'failed', 'upstream_error'
        finally:
            try:
                if upstream is not None:
                    with CancelScope(shield=True):
                        await upstream.body_iterator.aclose()
            finally:
                self.cleanup(active)
                if self.error is not None:
                    error_event = sse({'error': {'code': self.error}})
        if error_event is not None:
            yield error_event
