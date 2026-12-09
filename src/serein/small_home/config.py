from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
import os


@dataclass(frozen=True)
class ChatConfig:
    database: Path
    origin: str
    username: str
    password_env: str
    default_model: str
    models: tuple[str, ...]
    prompt: str = field(repr=False)

    def password(self):
        value = os.environ.get(self.password_env, '')
        if not 12 <= len(value) <= 1024:
            raise ValueError('Small Home password environment variable must contain 12–1024 characters')
        return value


def load_chat_config(raw, location):
    keys = {'database', 'origin', 'username', 'password_env', 'default_model', 'models', 'prompt'}
    if not isinstance(raw, dict) or set(raw) != keys:
        raise ValueError('small_home requires database, origin, username, password_env, default_model, models and prompt')
    if any(not isinstance(raw[key], str) or not raw[key].strip() for key in keys - {'models', 'prompt'}):
        raise ValueError('Invalid small_home configuration')
    models = raw['models']
    if (not isinstance(models, list) or not models or
            any(not isinstance(item, str) or not item.strip() or len(item) > 200 for item in models) or
            len(set(models)) != len(models) or raw['default_model'] not in models):
        raise ValueError('small_home.models must be unique and include the default model')
    if not isinstance(raw['prompt'], str) or len(raw['prompt']) > 16000:
        raise ValueError('small_home.prompt must be a string of up to 16000 characters')
    origin = urlsplit(raw['origin'])
    local = origin.hostname in {'localhost', '127.0.0.1', '::1'}
    if (not origin.hostname or origin.username is not None or origin.password is not None or
            origin.path or origin.query or origin.fragment or
            (origin.scheme != 'https' and not (origin.scheme == 'http' and local))):
        raise ValueError('small_home.origin requires an HTTPS origin or loopback HTTP origin')
    return ChatConfig(**{**raw, 'database': location(raw['database']), 'models': tuple(models)})
