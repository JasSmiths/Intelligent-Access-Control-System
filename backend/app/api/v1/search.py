from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import current_user
from app.db.session import get_db_session
from app.models import User
from app.models.enums import UserRole
from app.services.search import GlobalSearchResult, search

router = APIRouter()


@router.get("", response_model=list[GlobalSearchResult], response_model_exclude_none=True)
async def global_search(
    user: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    q: Annotated[str, Query(max_length=120)] = "",
    limit: Annotated[int, Query(ge=1, le=25)] = 12,
) -> list[GlobalSearchResult]:
    return await search(session, query=q.strip(), admin=user.role == UserRole.ADMIN, limit=limit)
