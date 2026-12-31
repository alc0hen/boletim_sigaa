import os
import json
import logging
from typing import Any, Optional
import redis.asyncio as aioredis
logger = logging.getLogger(__name__)
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
REDIS_CLIENT_NAME = os.getenv('REDIS_CLIENT_NAME', 'boletim-app')

def _make_redis_client() -> aioredis.Redis:
    return aioredis.from_url(
        REDIS_URL,
        decode_responses=True,
        max_connections=30,
        socket_timeout=3,
        socket_connect_timeout=1,
        socket_keepalive=True,
        health_check_interval=30,
        retry_on_timeout=True,
        client_name=REDIS_CLIENT_NAME,
    )


_default_client: aioredis.Redis = _make_redis_client()
client: aioredis.Redis = _default_client


async def run_redis(op):
    """Execute an async Redis operation, recreating the default pool if its loop closed."""
    global client, _default_client
    try:
        return await op(client)
    except (RuntimeError, AttributeError):
        if client is not _default_client:
            raise
        old = _default_client
        _default_client = _make_redis_client()
        client = _default_client
        try:
            await old.aclose()
        except Exception:
            pass
        return await op(client)
_DEFAULT_TTLS: dict[str, int] = {'profile': 3600, 'history': 7200, 'historico': 300, 'notas': 120}
_FALLBACK_TTL = 120
import time
_local_cache: dict[str, tuple[Any, float]] = {}
_MAX_LOCAL_CACHE = 4000

def _prune_local_cache():
    now = time.time()
    expired = [k for k, v in _local_cache.items() if now >= v[1]]
    for k in expired:
        del _local_cache[k]
    if len(_local_cache) > _MAX_LOCAL_CACHE:
        sorted_keys = sorted(_local_cache.keys(), key=lambda k: _local_cache[k][1])
        for k in sorted_keys[:len(_local_cache) - _MAX_LOCAL_CACHE]:
            del _local_cache[k]

def _make_key(namespace: str, identifier: str) -> str:
    return f'{namespace}:{identifier}'

def _resolve_ttl(namespace: str, ttl: Optional[int]=None) -> int:
    if ttl is not None:
        return ttl
    return _DEFAULT_TTLS.get(namespace, _FALLBACK_TTL)

async def get(namespace: str, identifier: str) -> Optional[Any]:
    key = _make_key(namespace, identifier)
    try:
        raw = await run_redis(lambda c: c.get(key))
    except Exception as exc:
        logger.warning('Redis GET failed for %s: %s', key, exc)
        if namespace != _TEMP_PWD_NS and key in _local_cache:
            val, exp = _local_cache[key]
            if time.time() < exp:
                return val
            else:
                del _local_cache[key]
        return None
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None

async def set(namespace: str, identifier: str, value: Any, ttl: Optional[int]=None) -> None:
    key = _make_key(namespace, identifier)
    resolved_ttl = _resolve_ttl(namespace, ttl)
    try:
        await run_redis(lambda c: c.set(key, json.dumps(value), ex=resolved_ttl))
    except Exception as exc:
        logger.warning('Redis SET failed for %s: %s', key, exc)
        if namespace != _TEMP_PWD_NS:
            _prune_local_cache()
            _local_cache[key] = (value, time.time() + resolved_ttl)

async def delete(namespace: str, identifier: str) -> None:
    key = _make_key(namespace, identifier)
    try:
        await run_redis(lambda c: c.delete(key))
    except Exception as exc:
        logger.warning('Redis DEL failed for %s: %s', key, exc)
    _local_cache.pop(key, None)
_TEMP_PWD_NS = 'sigaa_pwd'

def temp_password_ttl() -> int:
    try:
        return int(os.getenv('SIGAA_TEMP_PWD_TTL', '600'))
    except ValueError:
        logger.warning('SIGAA_TEMP_PWD_TTL inválido; usando 600 segundos.')
        return 600

async def set_temp_password(ref: str, password: str) -> None:
    from .models import get_cipher_suite
    try:
        encrypted = get_cipher_suite().encrypt(password.encode('utf-8')).decode('utf-8')
    except Exception as exc:
        logger.warning('Falha ao cifrar a senha temporária: %s', exc)
        return
    await set(_TEMP_PWD_NS, ref, encrypted, ttl=temp_password_ttl())

async def get_temp_password(ref: str) -> Optional[str]:
    encrypted = await get(_TEMP_PWD_NS, ref)
    if not encrypted:
        return None
    from .models import get_cipher_suite
    try:
        return get_cipher_suite().decrypt(encrypted.encode('utf-8')).decode('utf-8')
    except Exception as exc:
        logger.warning('Falha ao decifrar a senha temporária: %s', exc)
        return None

async def clear_temp_password(ref: str) -> None:
    if ref:
        await delete(_TEMP_PWD_NS, ref)

async def run_redis_test():
    import uuid
    import asyncio
    try:
        await asyncio.sleep(1)
        test_key = f'startup_test:{uuid.uuid4().hex}'
        test_val = f'test_value_{time.time()}'
        logger.info('🔄 Iniciando teste de conectividade (SET e GET) no Redis...')
        await client.set(test_key, test_val, ex=10)
        retrieved_val = await client.get(test_key)
        if retrieved_val == test_val:
            logger.info('✅ Redis: Troca de informações concluída com sucesso! Conexão estável.')
        else:
            logger.error(f'❌ Redis: Falha de integridade. Esperado {test_val}, recebido {retrieved_val}')
        await client.delete(test_key)
    except Exception as e:
        logger.error(f'❌ Redis: Falha completa na comunicação durante o teste de startup: {e}')