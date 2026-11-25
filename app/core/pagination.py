from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Query
from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class PageParams:
    limit: int = 20
    offset: int = 0


def get_page_params(
    limit: Annotated[int, Query(ge=1, le=100, description="Page size (max 100)")] = 20,
    offset: Annotated[int, Query(ge=0, description="Pagination offset")] = 0,
) -> PageParams:
    return PageParams(limit=limit, offset=offset)


class PaginatedResponse[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int
