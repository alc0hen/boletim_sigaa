from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import text, event
import secrets
from quart import session, request, abort
from functools import wraps

class Base(DeclarativeBase):
    pass
class _SessionFactoryProxy:
    """Delegate calls to the current async_sessionmaker so early imports stay valid."""

    def __init__(self):
        self._factory: async_sessionmaker[AsyncSession] | None = None

    def configure(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    def __call__(self, *args, **kwargs) -> AsyncSession:
        if self._factory is None:
            raise RuntimeError('Database has not been initialized via init_db().')
        return self._factory(*args, **kwargs)

    def __getattr__(self, name: str):
        if self._factory is None:
            raise AttributeError(name)
        return getattr(self._factory, name)


engine = None
db_session = _SessionFactoryProxy()

def init_db(database_url: str, **engine_kwargs):
    global engine
    if database_url.startswith('postgresql://'):
        database_url = database_url.replace('postgresql://', 'postgresql+asyncpg://', 1)
    elif database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql+asyncpg://', 1)
    elif database_url.startswith('sqlite:///'):
        database_url = database_url.replace('sqlite:///', 'sqlite+aiosqlite:///', 1)
    engine = create_async_engine(database_url, **engine_kwargs)
    if 'sqlite' in database_url:
        @event.listens_for(engine.sync_engine, 'connect')
        def _set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')
            cursor.execute('PRAGMA busy_timeout=5000')
            cursor.execute('PRAGMA synchronous=NORMAL')
            cursor.close()
    db_session.configure(async_sessionmaker(engine, expire_on_commit=False))

async def create_tables():
    def _migrate_encryption(sync_conn):
        from sqlalchemy import inspect
        from app.models import get_cipher_suite, hash_username
        inspector = inspect(sync_conn)
        tables = set(inspector.get_table_names())
        is_pg = sync_conn.dialect.name == 'postgresql'
        blob_type = 'BYTEA' if is_pg else 'BLOB'

        if 'users' in tables:
            cols = {c['name'] for c in inspector.get_columns('users')}
            if 'encrypted_name' not in cols:
                sync_conn.execute(text(f'ALTER TABLE users ADD COLUMN encrypted_name {blob_type}'))
            if 'name' in cols:
                rows = sync_conn.execute(text('SELECT id, name FROM users WHERE name IS NOT NULL AND encrypted_name IS NULL')).fetchall()
                if rows:
                    cipher = get_cipher_suite()
                    for uid, plain_name in rows:
                        enc = cipher.encrypt(str(plain_name).encode('utf-8'))
                        sync_conn.execute(text('UPDATE users SET encrypted_name = :enc WHERE id = :uid'), {'enc': enc, 'uid': uid})

        if 'linked_accounts' in tables:
            cols = {c['name'] for c in inspector.get_columns('linked_accounts')}
            if 'encrypted_username' not in cols:
                sync_conn.execute(text(f'ALTER TABLE linked_accounts ADD COLUMN encrypted_username {blob_type}'))
            if 'username_hash' not in cols:
                sync_conn.execute(text('ALTER TABLE linked_accounts ADD COLUMN username_hash VARCHAR(64)'))
                sync_conn.execute(text('CREATE INDEX IF NOT EXISTS ix_linked_accounts_username_hash ON linked_accounts (username_hash)'))
            if 'username' in cols:
                rows = sync_conn.execute(text('SELECT id, username FROM linked_accounts WHERE username IS NOT NULL AND (encrypted_username IS NULL OR username_hash IS NULL)')).fetchall()
                if rows:
                    cipher = get_cipher_suite()
                    for acc_id, plain_user in rows:
                        enc = cipher.encrypt(str(plain_user).encode('utf-8'))
                        u_hash = hash_username(plain_user)
                        sync_conn.execute(
                            text('UPDATE linked_accounts SET encrypted_username = :enc, username_hash = :uh WHERE id = :aid'),
                            {'enc': enc, 'uh': u_hash, 'aid': acc_id}
                        )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_encryption)
        for legacy_table in ('course_reviews', 'professor_reviews'):
            await conn.execute(text(f'DROP TABLE IF EXISTS {legacy_table}'))
    from app.models import MediaExigencia, Avaliacao
    from sqlalchemy import select, func, insert
    async with db_session() as s:
        result = await s.execute(select(MediaExigencia.id).limit(1))
        if not result.scalar():
            aggs = await s.execute(select(Avaliacao.disciplina_id, Avaliacao.professor_id, func.avg(Avaliacao.nota_exigencia).label('media'), func.count(Avaliacao.id).label('total')).group_by(Avaliacao.disciplina_id, Avaliacao.professor_id))
            rows = aggs.all()
            if rows:
                await s.execute(insert(MediaExigencia).values([{'disciplina_id': r.disciplina_id, 'professor_id': r.professor_id, 'media_exigencia': float(r.media), 'total_votos': r.total} for r in rows]))
                await s.commit()

async def close_db():
    if engine:
        await engine.dispose()

def generate_csrf_token():
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(32)
    return session['_csrf_token']


class GoogleOAuth:
    AUTHORIZE_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
    TOKEN_URL = 'https://oauth2.googleapis.com/token'
    USERINFO_URL = 'https://openidconnect.googleapis.com/v1/userinfo'

    def __init__(self):
        self.client_id = None
        self.client_secret = None

    def init_app(self, app):
        self.client_id = app.config['GOOGLE_CLIENT_ID']
        self.client_secret = app.config['GOOGLE_CLIENT_SECRET']

    def get_authorize_url(self, redirect_uri: str, state: str) -> str:
        import urllib.parse
        params = {'client_id': self.client_id, 'redirect_uri': redirect_uri, 'response_type': 'code', 'scope': 'openid email profile', 'state': state, 'access_type': 'offline', 'prompt': 'select_account'}
        return f'{self.AUTHORIZE_URL}?{urllib.parse.urlencode(params)}'

    async def exchange_code(self, code: str, redirect_uri: str) -> dict:
        import httpx
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(self.TOKEN_URL, data={'client_id': self.client_id, 'client_secret': self.client_secret, 'code': code, 'grant_type': 'authorization_code', 'redirect_uri': redirect_uri})
            resp.raise_for_status()
            return resp.json()

    async def get_userinfo(self, access_token: str) -> dict:
        import httpx
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(self.USERINFO_URL, headers={'Authorization': f'Bearer {access_token}'})
            resp.raise_for_status()
            return resp.json()
google_oauth = GoogleOAuth()