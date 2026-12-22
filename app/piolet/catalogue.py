"""Catalogue loading and search."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.piolet.models import Product

_WORD = re.compile(r"[a-z0-9àâçéèêëîïôûùüÿœ]+")


class _ProductSeed(BaseModel):
    ref: str = Field(min_length=1, max_length=16)
    name: str
    area_per_board_m2: Decimal = Field(gt=0)
    unit_price_eur: Decimal = Field(gt=0)
    stock: int = Field(ge=0)
    keywords: list[str] = []


class _CatalogueFile(BaseModel):
    products: list[_ProductSeed]


def seed_catalogue(session: Session, path: Path) -> int:
    """Insert products from the YAML file that are not in the database yet.

    Existing rows are left untouched so a restart never resets stock that
    reservations have already consumed. Returns the number inserted.
    """
    data = _CatalogueFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    existing = set(session.scalars(select(Product.ref)))
    inserted = 0
    for seed in data.products:
        if seed.ref in existing:
            continue
        session.add(
            Product(
                ref=seed.ref,
                name=seed.name,
                area_per_board_m2=seed.area_per_board_m2,
                unit_price_eur=seed.unit_price_eur,
                stock=seed.stock,
                keywords=",".join(k.lower() for k in seed.keywords),
            )
        )
        inserted += 1
    return inserted


@dataclass(frozen=True)
class SearchHit:
    product: Product
    score: int


def search_catalogue(session: Session, query: str) -> list[SearchHit]:
    """Keyword search, best match first.

    Each keyword found in the query scores one point; the product reference
    itself scores three. Products that match nothing are left out. Ties are
    returned together, which is how ambiguity shows up: "moisture-resistant
    boards" matches HYD and MINI equally, so the assistant asks which one.
    """
    text = query.lower()
    words = set(_WORD.findall(text.replace("-", " "))) | set(_WORD.findall(text))
    hits: list[SearchHit] = []
    for product in session.scalars(select(Product).order_by(Product.ref)):
        score = 3 if product.ref.lower() in words else 0
        for keyword in filter(None, product.keywords.split(",")):
            if (" " in keyword and keyword in text) or keyword in words:
                score += 1
        if score:
            hits.append(SearchHit(product, score))
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return hits


def top_matches(hits: list[SearchHit]) -> list[SearchHit]:
    """The hits sharing the best score."""
    if not hits:
        return []
    best = hits[0].score
    return [hit for hit in hits if hit.score == best]
