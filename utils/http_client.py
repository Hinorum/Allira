import httpx
import asyncio
import logging
from functools import wraps

logger = logging.getLogger(__name__)

# Обрывы уже открытого соединения, которые лечатся повтором: ReadError,
# WriteError и CloseError входят в httpx.NetworkError, RemoteProtocolError —
# в httpx.ProtocolError. Раньше здесь были только ConnectError и
# RemoteProtocolError, поэтому ReadError от Render/NAT/прокси сразу уходил
# наверх: LLM-модель считалась сломанной, а рынок — недоступным.
RETRYABLE_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.ProtocolError,
)

_client: httpx.AsyncClient | None = None


async def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _client


async def close_client():
    global _client
    if _client and not _client.is_closed:
        await _client.aclose()
        _client = None


def with_retry(max_retries: int = 2, base_delay: float = 1.0,
               retry_timeouts: bool = True):
    """Повторить операцию при сетевом сбое.

    retry_timeouts=False нужен вызовам с общим дедлайном (LLM): повтор
    зависшего запроса тратит бюджет пользователя, а не экономит его.
    Обрывы соединения (ReadError и т.п.) по-прежнему повторяются.
    """
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            last_error = None
            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except RETRYABLE_ERRORS as e:
                    if isinstance(e, httpx.TimeoutException) and not retry_timeouts:
                        raise
                    last_error = e
                    if attempt < max_retries:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(f"Retry {attempt + 1}/{max_retries} after {delay}s: {e}")
                        await asyncio.sleep(delay)
            raise last_error
        return wrapper
    return decorator
