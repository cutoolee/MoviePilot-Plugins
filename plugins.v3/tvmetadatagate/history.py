"""Read a bounded, ordered stream of newly settled MoviePilot television files."""
from __future__ import annotations

from sqlalchemy import and_, or_, select

from app.db.models.transferhistory import TransferHistory
from app.db.uow import run_sync_transaction
from app.schemas.types import MediaType


def new_tv_transfers(after: tuple[str, int], through: str, limit: int) -> list[dict]:
    date, item_id = after

    def read(session):
        rows = session.scalars(
            select(TransferHistory).where(
                TransferHistory.status.is_(True),
                TransferHistory.type == MediaType.TV.value,
                TransferHistory.date <= through,
                or_(TransferHistory.date > date, and_(
                    TransferHistory.date == date, TransferHistory.id > item_id,
                )),
            ).order_by(TransferHistory.date.asc(), TransferHistory.id.asc()).limit(limit)
        )
        return [row.to_dict() for row in rows]

    return run_sync_transaction(read)
