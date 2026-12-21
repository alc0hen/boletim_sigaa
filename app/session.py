from datetime import datetime, timezone
import json
import uuid

from quart.sessions import SessionInterface, SessionMixin
from werkzeug.datastructures import CallbackDict

from app import cache as app_cache


class RedisSession(CallbackDict, SessionMixin):
    def __init__(self, initial=None, sid=None, new=False):
        def on_update(self):
            self.modified = True

        super().__init__(initial, on_update)
        self.sid = sid
        self.new = new
        self.modified = False


class RedisSessionInterface(SessionInterface):
    session_class = RedisSession
    key_prefix = 'session:'

    def __init__(self, redis=None):
        self._explicit_redis = redis

    @property
    def redis(self):
        return self._explicit_redis if self._explicit_redis is not None else app_cache.client

    @redis.setter
    def redis(self, value):
        self._explicit_redis = value

    async def open_session(self, app, request):
        cookie_name = app.config.get('SESSION_COOKIE_NAME', 'session')
        sid = request.cookies.get(cookie_name)
        if not sid:
            sid = str(uuid.uuid4())
            return self.session_class(sid=sid, new=True)

        if self._explicit_redis is not None:
            try:
                val = await self._explicit_redis.get(self.key_prefix + sid)
                data = json.loads(val) if val is not None else None
            except Exception:
                data = None
        else:
            data = await app_cache.get('session', sid)

        if isinstance(data, dict):
            return self.session_class(data, sid=sid)
        return self.session_class(sid=sid, new=True)

    async def save_session(self, app, session, response):
        domain = self.get_cookie_domain(app)
        path = self.get_cookie_path(app)
        cookie_name = app.config.get('SESSION_COOKIE_NAME', 'session')

        if not session:
            if session.modified:
                if self._explicit_redis is not None:
                    await self._explicit_redis.delete(self.key_prefix + session.sid)
                else:
                    await app_cache.delete('session', session.sid)
                response.delete_cookie(cookie_name, domain=domain, path=path)
            return

        httponly = self.get_cookie_httponly(app)
        secure = self.get_cookie_secure(app)
        samesite = self.get_cookie_samesite(app)
        expires = self.get_expiration_time(app, session)

        ttl_seconds = 86400
        if expires:
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            ttl_seconds = max(1, int((expires - now).total_seconds()))

        payload = dict(session)
        if self._explicit_redis is not None:
            await self._explicit_redis.set(self.key_prefix + session.sid, json.dumps(payload), ex=ttl_seconds)
        else:
            await app_cache.set('session', session.sid, payload, ttl=ttl_seconds)

        response.set_cookie(
            cookie_name,
            session.sid,
            expires=expires,
            httponly=httponly,
            domain=domain,
            path=path,
            secure=secure,
            samesite=samesite,
        )
