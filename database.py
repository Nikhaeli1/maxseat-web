"""
database.py — Persistent storage for MaxSeat Alert System
Uses PostgreSQL (Neon on Vercel) via the DATABASE_URL env var (POSTGRES_URL also accepted).
Falls back to SQLite for local development when no database URL is set.

On Vercel every request can land on a different short-lived server, so this database is the
only shared state: users, vehicles (including the latest sensor reading), logs, login tokens
and profile pictures all live here.
"""

import os, json, time
from sqlalchemy import create_engine, Column, Integer, String, Text, LargeBinary, Float
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy import func

ON_VERCEL = bool(os.environ.get("VERCEL"))

# ── Connection setup ────────────────────────────────────────────────────────
def _find_database_url():
    """Returns (setting name, URL). Looks for DATABASE_URL, POSTGRES_URL, a prefixed version
    Vercel's Storage tab may create (e.g. STORAGE_DATABASE_URL / NEON_POSTGRES_URL), and as a
    last resort any setting whose value is a postgres:// link. Pooled URLs are preferred."""
    for name in ("DATABASE_URL", "POSTGRES_URL"):
        if os.environ.get(name, "").strip():
            return name, os.environ[name].strip()
    pooled = lambda n: "UNPOOLED" not in n and "NON_POOLING" not in n
    for name in sorted(os.environ):
        if name.endswith(("_DATABASE_URL", "_POSTGRES_URL")) and pooled(name):
            value = os.environ[name].strip()
            if value.startswith(("postgres://", "postgresql://")):
                return name, value
    for name in sorted(os.environ):
        value = os.environ[name].strip()
        if pooled(name) and value.startswith(("postgres://", "postgresql://")):
            return name, value
    return "", ""

DB_URL_SOURCE, DATABASE_URL = _find_database_url()
# Names only (never values) of settings that look database-related. Shown to admins in the
# "no database" warning so a missing or misnamed setting is easy to spot.
DB_ENV_NAMES = sorted(n for n in os.environ if any(k in n for k in ("DATABASE", "POSTGRES", "NEON", "PGHOST")))

# Some hosts give postgres:// — SQLAlchemy 1.4+ needs postgresql+psycopg2://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

# Local dev fallback: SQLite file in the project root.
# On Vercel the project folder is read-only, so the fallback goes to /tmp — that data is
# wiped often and is NOT shared between servers. Always set DATABASE_URL on Vercel.
if not DATABASE_URL:
    if ON_VERCEL:
        print("[DB] WARNING: no DATABASE_URL — using a TEMPORARY SQLite file. "
              "Accounts and data will be lost on every deploy/restart. Connect a Neon database.")
        DATABASE_URL = "sqlite:////tmp/maxseat.db"
    else:
        DATABASE_URL = "sqlite:///./maxseat.db"

# What kind of storage is in use (shown by /api/health and to admins)
if ON_VERCEL and DATABASE_URL.startswith("sqlite"):
    DB_KIND = "temporary"        # Vercel without a database: data disappears
elif DATABASE_URL.startswith("sqlite"):
    DB_KIND = "sqlite"           # local development file
else:
    DB_KIND = "postgres"

# Serverless functions are frozen between requests, so a kept connection can go stale.
# Opening a brand-new connection to Neon for every query is slow, though (several network
# round trips each), and live pages ask for data every few seconds. So keep a tiny pool:
# pool_pre_ping tests a kept connection before use and quietly reconnects if it died while
# the function was frozen, and pool_recycle retires connections before Neon drops them.
# (Use Neon's *pooled* connection string.)
if ON_VERCEL and not DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, pool_size=1, max_overflow=4,
                           pool_pre_ping=True, pool_recycle=240, pool_timeout=10)
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


# ── ORM models (all data stored as JSON text for schema flexibility) ────────
class DBUser(Base):
    __tablename__ = "ms_users"
    username = Column(String, primary_key=True, index=True)
    data     = Column(Text, nullable=False)


class DBPuv(Base):
    __tablename__ = "ms_puvs"
    id   = Column(Integer, primary_key=True)
    data = Column(Text, nullable=False)


class DBAuditLog(Base):
    __tablename__ = "ms_audit_logs"
    id   = Column(Integer, primary_key=True, autoincrement=True)
    data = Column(Text, nullable=False)


class DBCitation(Base):
    __tablename__ = "ms_citations"
    id   = Column(Integer, primary_key=True, autoincrement=True)
    data = Column(Text, nullable=False)


class DBComplaint(Base):
    __tablename__ = "ms_complaints"
    id   = Column(Integer, primary_key=True, autoincrement=True)
    data = Column(Text, nullable=False)


class DBToken(Base):
    """Mobile app login tokens (enforcer and passenger). Kept here, not in memory,
    so a token issued by one server is accepted by every other server."""
    __tablename__ = "ms_tokens"
    token   = Column(String, primary_key=True)
    kind    = Column(String, index=True, nullable=False)
    data    = Column(Text, nullable=False)
    created = Column(Float, nullable=False)


class DBAvatar(Base):
    """Profile pictures. Vercel can't save uploaded files to disk, so images go here."""
    __tablename__ = "ms_avatars"
    username     = Column(String, primary_key=True)
    content_type = Column(String, nullable=False)
    image        = Column(LargeBinary, nullable=False)


class DBReportPhoto(Base):
    """Proof photos a field officer takes when resolving a passenger report:
    the plate number and the PUV itself. Vercel can't keep files on disk, so they go here."""
    __tablename__ = "ms_report_photos"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    serial       = Column(String, index=True, nullable=False)
    kind         = Column(String, nullable=False)
    content_type = Column(String, nullable=False)
    image        = Column(LargeBinary, nullable=False)
    created      = Column(Float, nullable=False)


class DBRecord(Base):
    """Things that pile up over time, one row each:
    kind "status"   – a vehicle's sensor box went online/offline, overload or heat started/ended
    kind "reading"  – a passenger count / temperature reading (saved when it changes, or once a minute)
    kind "gnss"     – a GPS position (saved when the vehicle moves, or once a minute)
    kind "dispatch" – a dispatch order the LTFRB sent to field officers
    kind "seat"     – the LTFRB approved or turned down a seating setup
    ref is the vehicle id (as text), ts is Unix time."""
    __tablename__ = "ms_records"
    id   = Column(Integer, primary_key=True, autoincrement=True)
    kind = Column(String, index=True, nullable=False)
    ref  = Column(String, index=True, nullable=False, default="")
    ts   = Column(Float, index=True, nullable=False)
    data = Column(Text, nullable=False)


# ── Schema creation ─────────────────────────────────────────────────────────
def init_db():
    """Create all tables if they don't already exist."""
    Base.metadata.create_all(engine)


# ── Users ───────────────────────────────────────────────────────────────────
def db_save_user(username: str, data: dict):
    try:
        with SessionLocal() as session:
            existing = session.get(DBUser, username)
            if existing:
                existing.data = json.dumps(data)
            else:
                session.add(DBUser(username=username, data=json.dumps(data)))
            session.commit()
    except Exception as e:
        print(f"[DB] db_save_user error: {e}")
        raise   # never pretend data was saved


def db_delete_user(username: str):
    try:
        with SessionLocal() as session:
            user = session.get(DBUser, username)
            if user:
                session.delete(user)
                session.commit()
    except Exception as e:
        print(f"[DB] db_delete_user error: {e}")
        raise   # never pretend data was saved


def db_load_users(strict: bool = False) -> dict:
    try:
        with SessionLocal() as session:
            rows = session.query(DBUser).all()
            return {row.username: json.loads(row.data) for row in rows}
    except Exception as e:
        print(f"[DB] db_load_users error: {e}")
        if strict:
            raise
        return {}


# ── PUVs ────────────────────────────────────────────────────────────────────
def db_save_puv(puv_id: int, data: dict):
    try:
        with SessionLocal() as session:
            existing = session.get(DBPuv, puv_id)
            if existing:
                existing.data = json.dumps(data)
            else:
                session.add(DBPuv(id=puv_id, data=json.dumps(data)))
            session.commit()
    except Exception as e:
        print(f"[DB] db_save_puv error: {e}")
        raise   # never pretend data was saved


def db_delete_puv(puv_id: int):
    try:
        with SessionLocal() as session:
            puv = session.get(DBPuv, puv_id)
            if puv:
                session.delete(puv)
                session.commit()
    except Exception as e:
        print(f"[DB] db_delete_puv error: {e}")
        raise   # never pretend data was saved


def db_load_puvs(strict: bool = False) -> list:
    try:
        with SessionLocal() as session:
            rows = session.query(DBPuv).all()
            return [json.loads(row.data) for row in rows]
    except Exception as e:
        print(f"[DB] db_load_puvs error: {e}")
        if strict:
            raise
        return []


def db_live_snapshot() -> tuple:
    """Everything the live feed needs, in ONE database round trip session:
    (vehicles, number of citations, complaints signature). Raises if the database can't be read.
    The complaints signature also changes when a report is marked reviewed or resolved,
    so open pages refresh for the passenger reports too."""
    with SessionLocal() as session:
        puvs = [json.loads(row.data) for row in session.query(DBPuv).all()]
        n_citations  = session.query(func.count(DBCitation.id)).scalar() or 0
        n_complaints = session.query(func.count(DBComplaint.id)).scalar() or 0
        n_reviewed   = session.query(func.count(DBComplaint.id)).filter(DBComplaint.data.contains('"status": "reviewed"')).scalar() or 0
        n_resolved   = session.query(func.count(DBComplaint.id)).filter(DBComplaint.data.contains('"status": "resolved"')).scalar() or 0
    return puvs, n_citations, f"{n_complaints}.{n_reviewed}.{n_resolved}"


# ── Audit logs ───────────────────────────────────────────────────────────────
def db_append_audit(data: dict):
    try:
        with SessionLocal() as session:
            session.add(DBAuditLog(data=json.dumps(data)))
            session.commit()
    except Exception as e:
        print(f"[DB] db_append_audit error: {e}")
        raise   # never pretend data was saved


def db_load_audit_logs(limit: int = 1000) -> list:
    """Newest first. Capped so the log doesn't slow every page load as it grows."""
    try:
        with SessionLocal() as session:
            rows = session.query(DBAuditLog).order_by(DBAuditLog.id.desc()).limit(limit).all()
            return [json.loads(row.data) for row in rows]
    except Exception as e:
        print(f"[DB] db_load_audit_logs error: {e}")
        return []


# ── Citations ────────────────────────────────────────────────────────────────
def db_append_citation(data: dict):
    try:
        with SessionLocal() as session:
            session.add(DBCitation(data=json.dumps(data)))
            session.commit()
    except Exception as e:
        print(f"[DB] db_append_citation error: {e}")
        raise   # never pretend data was saved


def db_load_citations(strict: bool = False) -> list:
    try:
        with SessionLocal() as session:
            rows = session.query(DBCitation).all()
            return [json.loads(row.data) for row in rows]
    except Exception as e:
        print(f"[DB] db_load_citations error: {e}")
        if strict:
            raise
        return []


# ── Complaints ───────────────────────────────────────────────────────────────
def db_append_complaint(data: dict):
    try:
        with SessionLocal() as session:
            session.add(DBComplaint(data=json.dumps(data)))
            session.commit()
    except Exception as e:
        print(f"[DB] db_append_complaint error: {e}")
        raise   # never pretend data was saved


def db_update_complaint(serial: str, changes: dict):
    """Merge `changes` into the saved complaint with this serial. Returns the updated record,
    or None if no complaint has that serial. Raises if the database can't be written."""
    with SessionLocal() as session:
        for row in session.query(DBComplaint).filter(DBComplaint.data.contains(serial)).all():
            data = json.loads(row.data)
            if data.get("serial") == serial:
                data.update(changes)
                row.data = json.dumps(data)
                session.commit()
                return data
    return None


def db_load_complaints(strict: bool = False) -> list:
    try:
        with SessionLocal() as session:
            rows = session.query(DBComplaint).all()
            return [json.loads(row.data) for row in rows]
    except Exception as e:
        print(f"[DB] db_load_complaints error: {e}")
        if strict:
            raise
        return []


# ── Login tokens (mobile apps) ──────────────────────────────────────────────
class TokenStore:
    """Dict-like store for Bearer tokens, backed by the database.
    Supports the operations main.py uses: get, [] =, pop, items."""
    MAX_AGE = 30 * 24 * 3600          # tokens expire after 30 days

    def __init__(self, kind: str):
        self.kind = kind

    def get(self, token, default=None, strict=False):
        """strict=True: raise if the database can't be reached, so a busy database
        isn't mistaken for "this login is no longer valid" (which signs people out)."""
        if not token:
            return default
        try:
            with SessionLocal() as session:
                row = session.get(DBToken, token)
                if not row or row.kind != self.kind:
                    return default
                if time.time() - row.created > self.MAX_AGE:
                    session.delete(row)
                    session.commit()
                    return default
                return json.loads(row.data)
        except Exception as e:
            print(f"[DB] token get error: {e}")
            if strict:
                raise
            return default

    def __setitem__(self, token, value):
        try:
            with SessionLocal() as session:
                row = session.get(DBToken, token)
                if row:
                    row.data, row.kind, row.created = json.dumps(value), self.kind, time.time()
                else:
                    session.add(DBToken(token=token, kind=self.kind, data=json.dumps(value), created=time.time()))
                session.commit()
        except Exception as e:
            print(f"[DB] token save error: {e}")
            raise   # a login token that wasn't saved would fail on the next request

    def __delitem__(self, token):
        self.pop(token, None)

    def pop(self, token, default=None):
        try:
            with SessionLocal() as session:
                row = session.get(DBToken, token)
                if not row or row.kind != self.kind:
                    return default
                value = json.loads(row.data)
                session.delete(row)
                session.commit()
                return value
        except Exception as e:
            print(f"[DB] token delete error: {e}")
            return default

    def items(self):
        try:
            with SessionLocal() as session:
                rows = session.query(DBToken).filter(DBToken.kind == self.kind).all()
                return [(r.token, json.loads(r.data)) for r in rows]
        except Exception as e:
            print(f"[DB] token list error: {e}")
            return []


# ── Passenger report proof photos ───────────────────────────────────────────
def db_save_report_photo(serial: str, kind: str, content_type: str, image: bytes) -> int:
    try:
        with SessionLocal() as session:
            row = DBReportPhoto(serial=serial, kind=kind, content_type=content_type, image=image, created=time.time())
            session.add(row)
            session.commit()
            return row.id
    except Exception as e:
        print(f"[DB] db_save_report_photo error: {e}")
        raise   # never pretend data was saved


def db_load_report_photo(photo_id: int):
    """Returns (serial, content_type, bytes) or None."""
    try:
        with SessionLocal() as session:
            row = session.get(DBReportPhoto, int(photo_id))
            return (row.serial, row.content_type, row.image) if row else None
    except Exception as e:
        print(f"[DB] db_load_report_photo error: {e}")
        return None


def db_delete_report_photo(photo_id: int):
    try:
        with SessionLocal() as session:
            row = session.get(DBReportPhoto, int(photo_id))
            if row:
                session.delete(row)
                session.commit()
    except Exception as e:
        print(f"[DB] db_delete_report_photo error: {e}")


# ── Profile pictures ────────────────────────────────────────────────────────
def db_save_avatar(username: str, content_type: str, image: bytes):
    try:
        with SessionLocal() as session:
            row = session.get(DBAvatar, username)
            if row:
                row.content_type, row.image = content_type, image
            else:
                session.add(DBAvatar(username=username, content_type=content_type, image=image))
            session.commit()
    except Exception as e:
        print(f"[DB] db_save_avatar error: {e}")
        raise   # never pretend data was saved


def db_load_avatar(username: str):
    """Returns (content_type, bytes) or None."""
    try:
        with SessionLocal() as session:
            row = session.get(DBAvatar, username)
            return (row.content_type, row.image) if row else None
    except Exception as e:
        print(f"[DB] db_load_avatar error: {e}")
        return None


def db_delete_avatar(username: str):
    try:
        with SessionLocal() as session:
            row = session.get(DBAvatar, username)
            if row:
                session.delete(row)
                session.commit()
    except Exception as e:
        print(f"[DB] db_delete_avatar error: {e}")
        raise   # never pretend data was saved


# ── Records: vehicle logs, dispatch orders, seating decisions ───────────────
def _record_out(row) -> dict:
    out = json.loads(row.data)
    out.update(id=row.id, kind=row.kind, ref=row.ref, ts=row.ts)
    return out


def db_add_records(items: list) -> list:
    """items: [(kind, ref, ts, data), ...] saved in one go. Returns the new ids."""
    if not items:
        return []
    try:
        with SessionLocal() as session:
            rows = [DBRecord(kind=k, ref=str(r or ""), ts=float(ts), data=json.dumps(d)) for k, r, ts, d in items]
            session.add_all(rows)
            session.commit()
            return [row.id for row in rows]
    except Exception as e:
        print(f"[DB] db_add_records error: {e}")
        raise   # never pretend data was saved


def db_update_record(record_id: int, data: dict):
    try:
        with SessionLocal() as session:
            row = session.get(DBRecord, int(record_id))
            if row:
                row.data = json.dumps({k: v for k, v in data.items() if k not in ("id", "kind", "ref", "ts")})
                session.commit()
    except Exception as e:
        print(f"[DB] db_update_record error: {e}")
        raise


def db_get_record(record_id: int):
    try:
        with SessionLocal() as session:
            row = session.get(DBRecord, int(record_id))
            return _record_out(row) if row else None
    except Exception as e:
        print(f"[DB] db_get_record error: {e}")
        return None


def db_load_records(kinds, ref=None, since: float = None, limit: int = 500, oldest_first: bool = False) -> list:
    """Newest first (or oldest first), at most `limit` rows."""
    kinds = [kinds] if isinstance(kinds, str) else list(kinds)
    try:
        with SessionLocal() as session:
            q = session.query(DBRecord).filter(DBRecord.kind.in_(kinds))
            if ref is not None:
                q = q.filter(DBRecord.ref == str(ref))
            if since is not None:
                q = q.filter(DBRecord.ts >= float(since))
            q = q.order_by(DBRecord.ts.asc() if oldest_first else DBRecord.ts.desc(), DBRecord.id.desc())
            return [_record_out(row) for row in q.limit(limit).all()]
    except Exception as e:
        print(f"[DB] db_load_records error: {e}")
        return []


def db_prune_records(kinds, older_than: float):
    """Drop old log rows so the table doesn't grow forever."""
    kinds = [kinds] if isinstance(kinds, str) else list(kinds)
    try:
        with SessionLocal() as session:
            session.query(DBRecord).filter(DBRecord.kind.in_(kinds), DBRecord.ts < float(older_than)).delete(synchronize_session=False)
            session.commit()
    except Exception as e:
        print(f"[DB] db_prune_records error: {e}")
