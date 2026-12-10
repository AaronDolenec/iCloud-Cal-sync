"""Datenbankmodell (SQLite über SQLAlchemy)."""
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import (Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
                        create_engine, event, inspect, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from sqlalchemy.types import TypeDecorator

from . import settings


def utcnow():
    return datetime.now(timezone.utc)


if settings.DATABASE_URL.startswith("sqlite:///"):
    Path(settings.DATABASE_URL.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(settings.DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 30},
                       pool_pre_ping=True)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(conn, _):
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=30000")   # gleichzeitige Schreiber warten statt „database is locked“
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.close()


SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class AwareDT(TypeDecorator):
    """SQLite speichert ohne Zeitzone – intern UTC, beim Lesen wieder aware."""
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=timezone.utc) if value is not None else None


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(150), unique=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    oidc_sub: Mapped[Optional[str]] = mapped_column(String(300), unique=True, nullable=True)
    ics_token: Mapped[str] = mapped_column(String(64), default="")  # geheimer Link für Sammel-ICS
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    notify_email: Mapped[str] = mapped_column(String(200), default="")   # abweichende Adresse (optional)
    notify_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    @property
    def effective_email(self):
        return (self.notify_email or self.email or "").strip()
    created_at: Mapped[datetime] = mapped_column(AwareDT, default=utcnow)


class Account(Base):
    """CalDAV-Ziel (z. B. iCloud mit app-spezifischem Passwort)."""
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(500), default="https://caldav.icloud.com/")
    username: Mapped[str] = mapped_column(String(200))
    password_enc: Mapped[str] = mapped_column(Text)
    feeds: Mapped[list["Feed"]] = relationship(back_populates="account")
    shares: Mapped[list["CalendarShare"]] = relationship(back_populates="account")

    @property
    def password_missing(self):
        from .crypto import decrypt
        try:
            return decrypt(self.password_enc) == ""
        except Exception:
            return True


class Feed(Base):
    """Eine ICS-Quelle, die in einen Zielkalender geschrieben wird."""
    __tablename__ = "feeds"
    __table_args__ = (UniqueConstraint("owner_id", "key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(40))          # Teil der Event-UID, nach erstem Sync fix
    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(1000))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=30)
    past_days: Mapped[int] = mapped_column(Integer, default=1)

    account_id: Mapped[Optional[int]] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    calendar_url: Mapped[str] = mapped_column(String(1000), default="")
    calendar_name: Mapped[str] = mapped_column(String(200), default="")

    match_mode: Mapped[str] = mapped_column(String(3), default="all")  # veraltet: any → beim Start in Regeln überführt
    remove_properties: Mapped[str] = mapped_column(String(200), default="")  # komma-getrennt
    title_regex: Mapped[str] = mapped_column(String(300), default="")
    title_replace: Mapped[str] = mapped_column(String(300), default="")
    summary_prefix: Mapped[str] = mapped_column(String(100), default="")
    location_override: Mapped[str] = mapped_column(String(300), default="")
    keep_source_alarms: Mapped[bool] = mapped_column(Boolean, default=False)
    alarms_first_of_day: Mapped[bool] = mapped_column(Boolean, default=False)   # nur 1. Termin am Tag erinnern
    check_conflicts: Mapped[bool] = mapped_column(Boolean, default=False)
    conflicts: Mapped[str] = mapped_column(Text, default="[]")  # JSON, Stand letzter Sync

    last_sync_at: Mapped[Optional[datetime]] = mapped_column(AwareDT, nullable=True)
    last_status: Mapped[str] = mapped_column(String(20), default="neu")
    last_error: Mapped[str] = mapped_column(Text, default="")
    fail_count: Mapped[int] = mapped_column(Integer, default=0)   # aufeinanderfolgende Fehler (Backoff)

    account: Mapped[Optional[Account]] = relationship(back_populates="feeds")
    rules: Mapped[list["Rule"]] = relationship(cascade="all, delete-orphan", order_by="Rule.id")
    alarms: Mapped[list["AlarmSpec"]] = relationship(cascade="all, delete-orphan", order_by="AlarmSpec.id")
    events: Mapped[list["SyncedEvent"]] = relationship(cascade="all, delete-orphan")
    runs: Mapped[list["SyncRun"]] = relationship(cascade="all, delete-orphan")
    shifts: Mapped[list["ShiftLog"]] = relationship(cascade="all, delete-orphan")

    @property
    def removed(self):
        return [p for p in self.remove_properties.split(",") if p]


class Rule(Base):
    __tablename__ = "rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id", ondelete="CASCADE"))
    field: Mapped[str] = mapped_column(String(30))     # SUMMARY | LOCATION | DESCRIPTION | X-MICROSOFT-CDO-BUSYSTATUS | START_TIME | END_TIME
    op: Mapped[str] = mapped_column(String(20))        # equals | contains | startswith | regex | after | before
    value: Mapped[str] = mapped_column(String(300))
    negate: Mapped[bool] = mapped_column(Boolean, default=False)
    connector: Mapped[str] = mapped_column(String(3), default="and")   # Verknüpfung zur vorherigen Regel


class AlarmSpec(Base):
    """Erinnerung: kind=before (minutes vorher) oder kind=at (days_before Tage vorher um time)."""
    __tablename__ = "alarms"
    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10))
    minutes: Mapped[int] = mapped_column(Integer, default=0)
    days_before: Mapped[int] = mapped_column(Integer, default=1)
    time: Mapped[str] = mapped_column(String(5), default="18:00")
    only_if: Mapped[str] = mapped_column(String(200), default="")  # Regex auf Titel (optional)


class SyncedEvent(Base):
    """Von calsync angelegtes Event (Eigentumsnachweis)."""
    __tablename__ = "synced_events"
    __table_args__ = (UniqueConstraint("feed_id", "uid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id", ondelete="CASCADE"))
    uid: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(String(1000))
    hash: Mapped[str] = mapped_column(String(64), default="")
    end_iso: Mapped[str] = mapped_column(String(40))
    summary: Mapped[str] = mapped_column(String(300), default="")
    start_iso: Mapped[str] = mapped_column(String(40), default="")
    ics: Mapped[str] = mapped_column(Text, default="")  # zuletzt geschriebener Inhalt (für Sammel-ICS)


class CalendarShare(Base):
    """Freigabe: ganze CalDAV-Kalender als ICS-Link (z. B. für Familie). Inhalt wird zwischengespeichert."""
    __tablename__ = "calendar_shares"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    name: Mapped[str] = mapped_column(String(100))
    calendars: Mapped[str] = mapped_column(Text, default="[]")     # JSON [[url, name], …]
    token: Mapped[str] = mapped_column(String(64), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    past_days: Mapped[int] = mapped_column(Integer, default=30)
    future_days: Mapped[int] = mapped_column(Integer, default=365)
    hide_details: Mapped[bool] = mapped_column(Boolean, default=False)  # nur „Belegt“
    interval_minutes: Mapped[int] = mapped_column(Integer, default=30)
    cached_ics: Mapped[str] = mapped_column(Text, default="")
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    last_refresh_at: Mapped[Optional[datetime]] = mapped_column(AwareDT, nullable=True)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(AwareDT, nullable=True)
    last_status: Mapped[str] = mapped_column(String(20), default="neu")
    last_error: Mapped[str] = mapped_column(Text, default="")
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    account: Mapped[Account] = relationship(back_populates="shares")

    @property
    def calendar_list(self):
        import json
        try:
            return [tuple(x) for x in json.loads(self.calendars or "[]")]
        except ValueError:
            return []


class AppConfig(Base):
    """Allgemeine Einstellungen (eine Zeile, vom Admin gepflegt)."""
    __tablename__ = "app_config"
    id: Mapped[int] = mapped_column(primary_key=True)
    oidc_admin_group: Mapped[str] = mapped_column(String(200), default="")   # Mitglieder werden Admins
    base_url: Mapped[str] = mapped_column(String(300), default="")
    oidc_discovery_url: Mapped[str] = mapped_column(String(500), default="")
    oidc_client_id: Mapped[str] = mapped_column(String(300), default="")
    oidc_client_secret_enc: Mapped[str] = mapped_column(Text, default="")
    oidc_name: Mapped[str] = mapped_column(String(100), default="")
    oidc_auto_redirect: Mapped[bool] = mapped_column(Boolean, default=False)
    oidc_admin_username: Mapped[str] = mapped_column(String(150), default="")
    oidc_extra_scopes: Mapped[str] = mapped_column(String(300), default="")
    oidc_groups_claim: Mapped[str] = mapped_column(String(100), default="")


def app_config(db):
    cfg = db.get(AppConfig, 1)
    if cfg is None:
        cfg = AppConfig(id=1)
        db.add(cfg)
        db.commit()
    return cfg


class MailConfig(Base):
    """SMTP-Einstellungen (eine Zeile, vom Admin gepflegt)."""
    __tablename__ = "mail_config"
    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    host: Mapped[str] = mapped_column(String(200), default="")
    port: Mapped[int] = mapped_column(Integer, default=587)
    security: Mapped[str] = mapped_column(String(10), default="starttls")   # starttls | ssl | none
    username: Mapped[str] = mapped_column(String(200), default="")
    password_enc: Mapped[str] = mapped_column(Text, default="")
    from_addr: Mapped[str] = mapped_column(String(200), default="")
    from_name: Mapped[str] = mapped_column(String(100), default="calsync")
    fail_threshold: Mapped[int] = mapped_column(Integer, default=2)      # Fehlschläge in Folge bis zur Mail
    reminder_days: Mapped[int] = mapped_column(Integer, default=7)       # Erinnerung, solange ungelöst (0 = nie)
    send_recovery: Mapped[bool] = mapped_column(Boolean, default=True)   # Mail, wenn es wieder läuft


class Alert(Base):
    """Offenes Problem (Konto oder Quelle) für Benachrichtigungen. Wird bei Erfolg gelöscht."""
    __tablename__ = "alerts"
    __table_args__ = (UniqueConstraint("kind", "ref_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10))          # account | feed
    ref_id: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(30))      # siehe notify.CATEGORIES
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    first_failed_at: Mapped[datetime] = mapped_column(AwareDT, default=utcnow)
    last_error: Mapped[str] = mapped_column(Text, default="")
    notified_at: Mapped[Optional[datetime]] = mapped_column(AwareDT, nullable=True)
    notify_count: Mapped[int] = mapped_column(Integer, default=0)


class ShiftLog(Base):
    """Dauerhafte Liste der übernommenen Termine für die Stunden-Statistik.

    Unabhängig von SyncedEvent: bleibt bei „Events löschen“ erhalten; abgesagte künftige Termine fliegen raus.
    """
    __tablename__ = "shift_log"
    __table_args__ = (UniqueConstraint("feed_id", "uid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id", ondelete="CASCADE"))
    uid: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(String(300), default="")
    start_iso: Mapped[str] = mapped_column(String(40))
    end_iso: Mapped[str] = mapped_column(String(40))


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(AwareDT, default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(AwareDT, nullable=True)
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual | schedule | dryrun | purge
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="running")  # ok | warning | error
    created: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    deleted: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    conflicts: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[str] = mapped_column(Text, default="[]")  # JSON-Liste
    feed: Mapped[Feed] = relationship(back_populates="runs")


def _sql_literal(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def migrate(eng=None):
    """Fehlende Spalten in bestehenden Tabellen ergänzen (einfaches Auto-Migrate für SQLite)."""
    eng = eng or engine
    insp = inspect(eng)
    with eng.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                sql = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(eng.dialect)}'
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                if default is not None:
                    sql += " DEFAULT " + _sql_literal(default)
                conn.execute(text(sql))


def init_db(eng=None):
    eng = eng or engine
    Base.metadata.create_all(eng)
    migrate(eng)
    with eng.begin() as conn:
        # früherer Schalter „eine Regel reicht (ODER)“ → Verknüpfung je Regel
        conn.execute(text("UPDATE rules SET connector = 'or' WHERE feed_id IN "
                          "(SELECT id FROM feeds WHERE match_mode = 'any')"))
        conn.execute(text("UPDATE feeds SET match_mode = 'all' WHERE match_mode = 'any'"))
