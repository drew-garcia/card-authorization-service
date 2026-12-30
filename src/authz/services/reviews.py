"""Read flagged decisions and record their operator resolution."""

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlmodel import Session

from authz.schemas import ReviewItem, ReviewResolution, ReviewResolutionRequest

_QUEUE = """
    SELECT 'authorization' AS source_type, a.id AS source_id,
        a.id AS authorization_id, a.card_id, a.network_request_id,
        a.amount_cents, a.review_reason, a.created_at
    FROM authorizations a WHERE a.review_reason IS NOT NULL
    UNION ALL
    SELECT 'advice', d.id, d.authorization_id, d.card_id,
        d.network_request_id, d.amount_cents, d.review_reason, d.created_at
    FROM advices d WHERE d.review_reason IS NOT NULL
"""


def _resolution(
    session: Session, source_type: str, source_id: UUID
) -> ReviewResolution | None:
    row = (
        session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
            text(
                "SELECT * FROM review_resolutions WHERE source_type = :kind AND source_id = :id"
            ),
            {"kind": source_type, "id": source_id},
        )
        .mappings()
        .first()
    )
    return ReviewResolution.model_validate(row) if row else None


def list_reviews(
    session: Session, *, status: str, limit: int, offset: int
) -> list[ReviewItem]:
    rows = (
        session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
            text(f"""
            SELECT q.*, r.id AS resolution_id
            FROM ({_QUEUE}) q LEFT JOIN review_resolutions r
                ON r.source_type = q.source_type AND r.source_id = q.source_id
            WHERE (:status = 'all' OR (:status = 'open' AND r.id IS NULL)
                OR (:status = 'resolved' AND r.id IS NOT NULL))
            ORDER BY q.created_at, q.source_type, q.source_id
            LIMIT :limit OFFSET :offset
        """),
            {"status": status, "limit": limit, "offset": offset},
        )
        .mappings()
        .all()
    )
    return [
        ReviewItem.model_validate(
            {
                **row,
                "resolution": _resolution(
                    session, row["source_type"], row["source_id"]
                ),
            }
        )
        for row in rows
    ]


def get_review(
    session: Session, source_type: str, source_id: UUID
) -> ReviewItem | None:
    row = (
        session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
            text(
                f"SELECT * FROM ({_QUEUE}) q WHERE q.source_type = :kind AND q.source_id = :id"
            ),
            {"kind": source_type, "id": source_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return ReviewItem.model_validate(
        {**row, "resolution": _resolution(session, source_type, source_id)}
    )


def resolve_review(
    session: Session,
    source_type: str,
    source_id: UUID,
    reviewer_id: str,
    request: ReviewResolutionRequest,
) -> ReviewResolution | None:
    if get_review(session, source_type, source_id) is None:
        return None
    row = (
        session.execute(  # pyright: ignore[reportDeprecated]  # raw SQL
            text("""
            INSERT INTO review_resolutions (id, source_type, source_id, reviewer_id, outcome, note)
            VALUES (:id, :kind, :source, :reviewer, :outcome, :note)
            ON CONFLICT (source_type, source_id) DO NOTHING
            RETURNING *
        """),
            {
                "id": uuid4(),
                "kind": source_type,
                "source": source_id,
                "reviewer": reviewer_id,
                "outcome": request.outcome,
                "note": request.note,
            },
        )
        .mappings()
        .first()
    )
    session.commit()
    return ReviewResolution.model_validate(row) if row else None
