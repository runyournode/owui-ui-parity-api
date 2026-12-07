import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name) or default)


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


@dataclass
class Settings:
    owui_url: str = 'http://localhost:8080'
    # Header Open WebUI reads the API key from (its CUSTOM_API_KEY_HEADER); "authorization" sends "Bearer <key>".
    owui_api_key_header: str = 'authorization'
    max_concurrent_runs: int = 32
    run_timeout: float = 900
    poll_interval: float = 0.25
    max_poll_interval: float = 1.0
    stream_poll_interval: float = 0.3
    keepalive_interval: float = 15
    http_timeout: float = 120
    cache_ttl: float = 60
    timezone: str | None = None
    redis_url: str | None = None

    @classmethod
    def from_env(cls) -> 'Settings':
        return cls(
            owui_url=(os.environ.get('OWUI_URL') or cls.owui_url).rstrip('/'),
            owui_api_key_header=(os.environ.get('OWUI_API_KEY_HEADER') or cls.owui_api_key_header).lower(),
            max_concurrent_runs=_int('MAX_CONCURRENT_RUNS', cls.max_concurrent_runs),
            run_timeout=_float('RUN_TIMEOUT', cls.run_timeout),
            poll_interval=_float('POLL_INTERVAL', cls.poll_interval),
            max_poll_interval=_float('MAX_POLL_INTERVAL', cls.max_poll_interval),
            stream_poll_interval=_float('STREAM_POLL_INTERVAL', cls.stream_poll_interval),
            keepalive_interval=_float('KEEPALIVE_INTERVAL', cls.keepalive_interval),
            http_timeout=_float('HTTP_TIMEOUT', cls.http_timeout),
            cache_ttl=_float('CACHE_TTL', cls.cache_ttl),
            timezone=os.environ.get('TIMEZONE') or os.environ.get('TZ') or None,
            redis_url=os.environ.get('REDIS_URL') or None,
        )
