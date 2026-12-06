import os
import secrets
from datetime import datetime, timezone

from sqlalchemy import (Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
                        create_engine, inspect, text, true)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


def _db_url():
    url = os.environ.get("DATABASE_URL", "sqlite:///./seatwatch.db")
    # Railway/Heroku style URLs use postgres://, SQLAlchemy wants postgresql+psycopg://
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def now():
    return datetime.now(timezone.utc)


def new_token():
    return secrets.token_urlsafe(24)


class Base(DeclarativeBase):
    pass


class Subscriber(Base):
    __tablename__ = "subscribers"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=new_token)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_confirm_sent: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    watches: Mapped[list["Watch"]] = relationship(back_populates="subscriber",
                                                  cascade="all, delete-orphan")


class Watch(Base):
    __tablename__ = "watches"
    __table_args__ = (UniqueConstraint("subscriber_id", "term", "crn"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id", ondelete="CASCADE"))
    term: Mapped[str] = mapped_column(String(10))
    term_desc: Mapped[str] = mapped_column(String(60))
    crn: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str] = mapped_column(String(10))
    course_number: Mapped[str] = mapped_column(String(10))
    section: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_notified: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A watch only counts once the email's owner has approved it. Sections added
    # from a browser that can't prove it owns the email wait here as pending,
    # with the code from the confirmation email that lists them.
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    pending_code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    subscriber: Mapped[Subscriber] = relationship(back_populates="watches")


class SectionState(Base):
    """Last-seen seat counts per section, so we only alert on a
    full -> open transition (same idea as your old state.json)."""
    __tablename__ = "section_state"
    term: Mapped[str] = mapped_column(String(10), primary_key=True)
    crn: Mapped[str] = mapped_column(String(10), primary_key=True)
    seats_available: Mapped[int | None] = mapped_column(Integer, nullable=True)
    seats_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_open: Mapped[bool] = mapped_column(Boolean, default=False)
    last_checked: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Notification(Base):
    """Outbox + log. Every email is written here first (status=pending),
    then the sender delivers it and marks it sent, or retries/fails it."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    subscriber_id: Mapped[int | None] = mapped_column(
        ForeignKey("subscribers.id", ondelete="SET NULL"), nullable=True, index=True)
    to_email: Mapped[str] = mapped_column(String(254))
    kind: Mapped[str] = mapped_column(String(20))  # "confirm" | "alert"
    subject: Mapped[str] = mapped_column(String(200))
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)  # pending|sent|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


engine = create_engine(_db_url(), pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db():
    Base.metadata.create_all(engine)
    _add_missing_columns()


def _add_missing_columns():
    """Tiny migration: create_all() makes new tables but never adds columns to
    existing ones, so add the ones newer versions introduced."""
    cols = {c["name"] for c in inspect(engine).get_columns("watches")}
    bool_true = "1" if engine.dialect.name == "sqlite" else "TRUE"
    with engine.begin() as conn:
        if "active" not in cols:
            conn.execute(text(f"ALTER TABLE watches ADD COLUMN active BOOLEAN NOT NULL DEFAULT {bool_true}"))
        if "pending_code" not in cols:
            conn.execute(text("ALTER TABLE watches ADD COLUMN pending_code VARCHAR(64)"))
