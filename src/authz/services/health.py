"""Health checks: is the database reachable from this process?"""

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session


def database_ok(session: Session) -> bool:
    """Run `SELECT 1`; False if the database can't be reached.

    SQLAlchemyError covers a refused connection, a timeout and an exhausted
    pool alike: for a readiness check they all mean "don't send traffic here".
    """
    try:
        session.execute(text("SELECT 1"))  # pyright: ignore[reportDeprecated]  # raw SQL
    except SQLAlchemyError:
        return False
    return True
