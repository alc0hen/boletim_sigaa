import os
import asyncio
import logging
from app import create_app
from hypercorn.asyncio import serve
from hypercorn.config import Config
app = create_app()
asgi_app = app
logger = logging.getLogger(__name__)
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
WS_URL = os.getenv('WS_URL')
REDIS_CLIENT_NAME = os.getenv('REDIS_CLIENT_NAME', 'boletim-app')
_bridge_ready = asyncio.Event()

def _ws_url_with_client(url: str) -> str:
    parsed = urlparse(url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    params.setdefault('client', REDIS_CLIENT_NAME)
    return urlunparse(parsed._replace(query=urlencode(params)))

def _get_bridge_port() -> int:
    redis_url = os.getenv('REDIS_URL', '')
    if redis_url:
        try:
            parsed = urlparse(redis_url)
            if parsed.port:
                return parsed.port
        except Exception:
            pass
    return int(os.getenv('REDIS_BRIDGE_PORT', '6379'))

async def handle_client(reader, writer):
    import websockets
    try:
        async with websockets.connect(_ws_url_with_client(WS_URL)) as ws:

            async def tcp_to_ws():
                while True:
                    data = await reader.read(4096)
                    if not data:
                        break
                    await ws.send(data)

            async def ws_to_tcp():
                async for msg in ws:
                    writer.write(msg if isinstance(msg, bytes) else msg.encode())
                    await writer.drain()

            tasks = [asyncio.create_task(tcp_to_ws()), asyncio.create_task(ws_to_tcp())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except Exception:
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

async def start_bridge():
    port = _get_bridge_port()
    try:
        server = await asyncio.start_server(handle_client, '127.0.0.1', port)
        logger.info(f'🚀 Ponte local do Redis ativa em 127.0.0.1:{port} -> {WS_URL}')
        _bridge_ready.set()
        async with server:
            await server.serve_forever()
    except OSError as e:
        logger.warning(f'⚠️ Não foi possível iniciar a ponte do Redis (porta {port} já está em uso?): {e}')
        _bridge_ready.set()

@app.before_serving
async def startup_tasks():
    if WS_URL:
        asyncio.create_task(start_bridge())
        try:
            await asyncio.wait_for(_bridge_ready.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass
    else:
        logger.info('WS_URL not set — Redis bridge disabled (using direct Redis connection)')
        
    from app.cache import run_redis_test
    asyncio.create_task(run_redis_test())

async def main():
    is_prod = os.environ.get('Render') or os.environ.get('FLASK_ENV') == 'production'
    config = Config()
    config.bind = [f"0.0.0.0:{os.getenv('PORT', '5000')}"]
    config.loglevel = 'info' if is_prod else 'debug'
    config.use_reloader = not is_prod
    await serve(app, config)
if __name__ == '__main__':
    asyncio.run(main())