"""Database engine and session factory helpers."""

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def create_bank_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy 2.x engine for the bank database."""
    return create_engine(database_url, pool_pre_ping=True)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a session factory that keeps ORM attributes readable after commit."""
    return sessionmaker(bind=engine, expire_on_commit=False)
