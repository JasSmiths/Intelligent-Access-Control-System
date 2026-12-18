"""Bounded registration lookup and lossless candidate ranking."""

from collections import Counter
from collections.abc import Iterable
from difflib import SequenceMatcher
from typing import Literal, TypedDict

from sqlalchemy import SQLColumnExpression, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models import Vehicle
from app.modules.lpr.base import normalize_registration_number


def normalized_vehicle_plate(value: SQLColumnExpression[str | None] = Vehicle.registration_number) -> ColumnElement[str]:
    # These constants also match the functional index under generic query plans.
    return func.upper(func.regexp_replace(
        value, literal_column("'[^A-Za-z0-9]'"),
        literal_column("''"), literal_column("'g'"),
    ))


def history_match(
    text: str, plate: SQLColumnExpression[str | None], *fields: SQLColumnExpression[str],
) -> ColumnElement[bool]:
    """Only registrations ignore formatting. Treat wildcard characters as literal text."""
    normalized = normalize_registration_number(text)
    registration = (
        normalized_vehicle_plate(plate).contains(normalized)
        if normalized and "%" not in text and "_" not in text
        else plate.icontains(text, autoescape=True)
    )
    return or_(registration, *(field.icontains(text, autoescape=True) for field in fields))


class PlateMatch(TypedDict):
    detected_registration_number: str
    outcome: Literal["exact", "corrected", "ambiguous"]
    registration_number: str | None
    normalized_registration_number: str | None
    similarity: float
    threshold: float
    exact: bool


async def exact_plate_match(
    session: AsyncSession, candidates: tuple[str, ...], threshold: float,
) -> PlateMatch | None:
    """Include inactive registrations. Two identities already establish a conflict."""
    exact = (await session.scalars(
        select(Vehicle.registration_number)
        .where(normalized_vehicle_plate().in_(candidates)).limit(2)
    )).all()
    return match_candidates(candidates, exact, threshold) if exact else None


async def has_plate_extension(session: AsyncSession, prefix: str) -> bool:
    """One indexed successor can justify waiting. It never supplies an identity."""
    plate = normalized_vehicle_plate()
    following = await session.scalar(select(plate).where(plate > prefix).order_by(plate).limit(1))
    return bool(following and following.startswith(prefix))


def fuzzy_registration_pattern(candidates: tuple[str, ...], threshold: float) -> str:
    """Necessary overlap for *any* candidate. Input plates are normalized ASCII."""
    filters: list[tuple[str, int]] = []
    for candidate in candidates:
        length = len(candidate)
        # With m matched characters the stored plate has length >= m. Even the
        # shortest possible supporting plate scores at most 2*m/(length + m).
        maximum = min(length, 32)  # Vehicle.registration_number is VARCHAR(32).
        minimum = next((m for m in range(maximum + 1) if 2 * m / (length + m) >= threshold), 33)
        if minimum > maximum:
            continue
        counts = Counter(candidate)
        char, frequency = counts.most_common(1)[0]
        required_repeats = minimum - (length - frequency)
        if required_repeats > 1:
            filters.append((char, required_repeats))
        else:
            filters.append(("".join(sorted(counts)), minimum))
    # Keep the database expression bounded for unusually large OCR candidate
    # sets. The union is a looser necessary condition and drops no candidates.
    if not filters:
        return "(?!)"  # No stored plate can reach the threshold.
    if len(filters) > 8:
        filters = [("".join(sorted(set("".join(chars for chars, _ in filters)))), min(n for _, n in filters))]
    patterns = []
    for chars, minimum in filters:
        if minimum == 0:
            return ""
        letters = chars + "".join(char.lower() for char in chars if char.isalpha())
        patterns.append(f"^([^{letters}]*[{letters}]){{{minimum}}}")
    return "|".join(dict.fromkeys(patterns))


def match_candidates(
    candidates: tuple[str, ...], registrations: Iterable[str], threshold: float,
    best: PlateMatch | None = None,
) -> PlateMatch | None:
    """Rank identities, not candidate order. Carry ties across streamed partitions.

    None means no match. A tie has a score but no authority, and only a
    strictly better identity can replace it. Each stored row scores once.
    """
    plates = tuple(normalize_registration_number(c) for c in candidates if c)
    for value in registrations:
        normalized = normalize_registration_number(value)
        if not normalized:
            continue
        score = 0.0
        cutoff = max(threshold, best["similarity"]) if best else threshold
        for detected in plates:
            if detected == normalized:
                score = 1.0
                break
            if cutoff == 1.0 or not detected:
                continue
            matcher = SequenceMatcher(a=detected, b=normalized)
            if matcher.real_quick_ratio() >= cutoff and matcher.quick_ratio() >= cutoff:
                score = max(score, matcher.ratio())
        # A correction must beat the configured threshold. Equal winning
        # scores above it still compete, including across streamed batches.
        if score < cutoff or (score < 1.0 and score <= threshold):
            continue
        tied = best is not None and score == best["similarity"]
        best = {
            "outcome": "ambiguous" if tied else "exact" if score == 1.0 else "corrected",
            "detected_registration_number": candidates[0],
            "registration_number": None if tied else value,
            "normalized_registration_number": None if tied else normalized,
            "similarity": score, "threshold": threshold, "exact": not tied and score == 1.0,
        }
    return best
