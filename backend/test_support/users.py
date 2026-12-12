"""Persist a synthetic operator for isolated database tests."""

import uuid

from app.db.session import AsyncSessionLocal
from app.models import User
from app.models.enums import UserRole


async def synthetic_user(role: UserRole = UserRole.ADMIN, active: bool = True) -> User:
    row = User(
        username=uuid.uuid4().hex,
        full_name="Synthetic Operator",
        password_hash="unused",
        role=role,
        is_active=active,
    )
    async with AsyncSessionLocal() as s:
        s.add(row)
        await s.commit()
    return row
