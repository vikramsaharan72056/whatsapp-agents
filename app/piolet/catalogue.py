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

# Scores, in half points so ties stay exact.
REF_SCORE = 6
KEYWORD_SCORE = 2
WEAK_KEYWORD_SCORE = 1


class _ProductSeed(BaseModel):
    ref: str = Field(min_length=1, max_length=16)
    name: str
    area_per_board_m2: Decimal = Field(gt=0)
    unit_price_eur: Decimal = Field(gt=0)
    stock: int = Field(ge=0)
    keywords: list[str] = []
    weak_keywords: list[str] = []


class _CatalogueFile(BaseModel):
    products: list[_ProductSeed]


def _normalize(text: str) -> str:
    """Lower case, hyphens as spaces: "Large-Format" -> "large format"."""
    return " ".join(str(word) for word in _WORD.findall(text.lower().replace("-", " ")))


def _join(words: list[str]) -> str:
    return ",".join(_normalize(word) for word in words if _normalize(word))


def seed_catalogue(session: Session, path: Path) -> int:
    """Load the YAML catalogue. Returns the number of products inserted.

    New products are inserted with their stock. For existing products the
    description, price and search words follow the file, but stock is left
    alone: reservations have consumed it since (scripts/reset_demo.py resets
    it on purpose). Quotes keep the price they were made with.
    """
    data = _CatalogueFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    existing = {product.ref: product for product in session.scalars(select(Product))}
    inserted = 0
    for seed in data.products:
        product = existing.get(seed.ref)
        if product is None:
            product = Product(ref=seed.ref, stock=seed.stock)
            session.add(product)
            inserted += 1
        product.name = seed.name
        product.area_per_board_m2 = seed.area_per_board_m2
        product.unit_price_eur = seed.unit_price_eur
        product.keywords = _join(seed.keywords)
        product.weak_keywords = _join(seed.weak_keywords)
    return inserted


@dataclass(frozen=True)
class SearchHit:
    product: Product
    score: int


def _matches(keyword: str, words: set[str], padded: str) -> bool:
    return f" {keyword} " in padded if " " in keyword else keyword in words


def search_catalogue(session: Session, query: str) -> list[SearchHit]:
    """Keyword search, best match first.

    A product's reference scores most, each keyword found in the query
    scores, and each weak keyword (generic words like "large") scores half:
    enough to pick between products that are otherwise equal, not enough to
    compete with a real keyword ("a large quantity of standard boards" is
    STD, not HYD). Hyphens do not matter. Products that match nothing are
    left out. Ties are returned together, which is how ambiguity shows up:
    "moisture-resistant boards" matches HYD and MINI equally, so the
    assistant asks which one.
    """
    text = _normalize(query)
    words = set(text.split())
    padded = f" {text} "
    hits: list[SearchHit] = []
    for product in session.scalars(select(Product).order_by(Product.ref)):
        score = REF_SCORE if product.ref.lower() in words else 0
        for keyword in filter(None, product.keywords.split(",")):
            if _matches(keyword, words, padded):
                score += KEYWORD_SCORE
        for keyword in filter(None, product.weak_keywords.split(",")):
            if _matches(keyword, words, padded):
                score += WEAK_KEYWORD_SCORE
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
