"""CacheManager must honour settings.redis_url (it used to read REDIS_URL and
fall back to a hardcoded LAN address)."""
from redis.exceptions import RedisError

import app.services.cache as cache_module
from app.core.config import settings


def test_cache_is_disabled_without_redis_url(monkeypatch):
    monkeypatch.setattr(settings, "redis_url", None)

    def _must_not_connect(*args, **kwargs):
        raise AssertionError("should not attempt a Redis connection")

    monkeypatch.setattr(cache_module.ConnectionPool, "from_url", _must_not_connect)

    assert cache_module.CacheManager().redis_client is None


def test_cache_connects_to_the_configured_url(monkeypatch):
    seen = []

    def _fake_from_url(url, **kwargs):
        seen.append(url)
        raise RedisError("unreachable")

    monkeypatch.setattr(settings, "redis_url", "redis://cache.internal:6380/2")
    monkeypatch.setattr(cache_module.ConnectionPool, "from_url", _fake_from_url)

    manager = cache_module.CacheManager()

    assert seen == ["redis://cache.internal:6380/2"]
    assert manager.redis_client is None  # unreachable -> degrades gracefully
