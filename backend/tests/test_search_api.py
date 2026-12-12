from unittest.mock import AsyncMock

from app.api.v1.search import global_search
from app.models import User
from app.models.enums import UserRole


async def test_search_empty_query_returns_no_backend_data() -> None:
    session = AsyncMock()
    assert await global_search(User(role=UserRole.STANDARD), session, q="  ") == []
    session.execute.assert_not_called()
