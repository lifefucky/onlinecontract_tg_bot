"""Full-catalogue retrieval and separate decisions about profile and SKU."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property, lru_cache

from matching.attributes import false_friend
from matching.catalog import Sku
from matching.product_match import ProductDescription, describe_product, product_evidence
from matching.products import (
    ambiguous_type,
    article_codes,
    ean_codes,
    outside_type,
    product_text,
    product_type,
    protected_type,
    same_type,
    specifications,
)

PROFILE_FIT = "fit"
PROFILE_REVIEW = "review"
PROFILE_OUT = "out"
SKU_MATCH = "match"
SKU_REVIEW = "review"
SKU_CONFLICT = "conflict"
SKU_NONE = "none"
ASSESSMENT_FIELDS = (
    "profile", "sku_match", "product_type", "match_reason",
    "sku_differences", "sku_missing", "match_methods",
)

_WORD = re.compile(r"[а-яa-z]+")
_ENDING = re.compile(r"^([а-я]{3,}?)(?:иями|ями|ами|ого|ему|ыми|ими|ный|ная|ные|овая|"
                     r"ая|яя|ую|ый|ий|ое|ее|ые|ие|ам|ям|ах|ях|ов|ев|ой|ом|ем|ия|ы|и|а|я|у|ю|е|о)$")
_STOP = frozenset("для из от без при под над или плюс шт кор упак упаковка россия цвет размер арт".split())
_ALIASES = (
    (r"\bд/\s*", "для "), (r"\bср[- ]?во\b", "средство"),
    (r"\bфейри\b", "fairy"), (r"\bдоместос\b", "domestos"),
    (r"\bсиллит\b", "cillit"), (r"\bсинергетик\b", "synergetic"),
    (r"\bмус\.", "мусора"), (r"\bпроф\.", "профессиональный"),
    (r"\bперламутров\w*", "перламутр"),
)
_ALIASES = tuple((re.compile(pattern), replacement) for pattern, replacement in _ALIASES)
_LEXICAL_LIMIT = 24
_NUMBER_UNIT_GAP = re.compile(r"(?<=\d)\s+(?=(?:мл|л|г|гр|кг|шт|мкм|см|мм)\b)")


def _title_key(norm: str) -> str:
    return _NUMBER_UNIT_GAP.sub("", norm).rstrip(" .;,:")


@lru_cache(maxsize=32_768)
def _terms(norm: str) -> frozenset[str]:
    for pattern, replacement in _ALIASES:
        norm = pattern.sub(replacement, norm)
    return frozenset(_ENDING.sub(r"\1", token) for token in _WORD.findall(norm)
                     if len(token) >= 3 and token not in _STOP)


@dataclass(frozen=True)
class Candidate:
    sku: Sku
    status: str
    methods: tuple[str, ...]
    differences: tuple[str, ...]
    missing: tuple[str, ...]


@dataclass(frozen=True)
class Assessment:
    profile: str
    product_type: str | None
    reason: str
    candidates: tuple[Candidate, ...] = ()

    @property
    def sku_match(self) -> str:
        return self.candidates[0].status if self.candidates else SKU_NONE


class PriceSearch:
    """Index the whole price list once. Semantic names come from a live or saved run."""

    def __init__(self, skus: Iterable[Sku]) -> None:
        self.skus = tuple(skus)
        self.names = tuple(product_text(sku.name) for sku in self.skus)
        self.kinds = tuple(product_type(name) for name in self.names)
        self.terms = tuple(_terms(name) for name in self.names)
        self.by_name: dict[str, list[int]] = defaultdict(list)
        self.by_title: dict[str, list[int]] = defaultdict(list)
        self.by_ean: dict[str, list[int]] = defaultdict(list)
        self.by_article: dict[str, list[int]] = defaultdict(list)
        self.by_type: dict[str, list[int]] = defaultdict(list)
        self.by_term: dict[str, list[int]] = defaultdict(list)
        for i, (sku, name, kind, terms) in enumerate(zip(self.skus, self.names, self.kinds, self.terms)):
            self.by_name[name].append(i)
            self.by_title[_title_key(name)].append(i)
            if sku.ean:
                self.by_ean[sku.ean].append(i)
            if kind:
                self.by_type[kind].append(i)
            for article in sorted(article_codes(name)):
                self.by_article[article].append(i)
            for term in sorted(terms):
                self.by_term[term].append(i)
        self.weight = {term: math.log1p(len(self.skus) / len(ids)) for term, ids in self.by_term.items()}

    @cached_property
    def product_index(self) -> dict[str, list[tuple[int, ProductDescription]]]:
        index = defaultdict(list)
        for i, sku in enumerate(self.skus):
            description = describe_product(sku.name)
            for key in {description.kind, description.head}:
                if key:
                    index[key].append((i, description))
        return index

    def product_candidates(self, text: str, *, disabled: frozenset[str], limit: int) -> list[tuple[Sku, str]]:
        request = describe_product(text)
        if not (request.kind or request.head):
            return []
        ranked = {}
        keys = [key for key in self.product_index if key == request.head or same_type(request.kind, key)
                or same_type(key, request.kind)]
        for key in keys:
            for i, description in self.product_index[key]:
                sku = self.skus[i]
                if i in ranked or sku.category.casefold() in disabled:
                    continue
                if evidence := product_evidence(request, description):
                    priority = (evidence == "exact", bool(request.kind and request.kind == description.kind),
                                len(request.context & description.context), -i)
                    ranked[i] = priority, evidence
        # Keep distinct catalogue entries in a stable order when descriptions give equal evidence.
        candidates = []
        seen = set()
        for i in sorted(ranked, key=lambda i: ranked[i][0], reverse=True):
            sku = self.skus[i]
            identity = sku.name, sku.ean, sku.sheet, sku.category
            if identity in seen:
                continue
            seen.add(identity)
            candidates.append((sku, ranked[i][1]))
            if len(candidates) == limit:
                break
        return candidates

    def assess(
        self,
        text: str,
        *,
        semantic: Iterable[str] = (),
        disabled: frozenset[str] = frozenset(),
        candidate_limit: int = 3,
        for_evaluation: bool = False,
    ) -> Assessment:
        norm = product_text(text)
        kind = product_type(norm)
        uncertain = ambiguous_type(norm, kind)
        sources: dict[int, set[str]] = defaultdict(set)

        def enabled(i: int) -> bool:
            return self.skus[i].category.casefold() not in disabled

        def add(ids: Iterable[int], method: str) -> None:
            for i in ids:
                if enabled(i):
                    sources[i].add(method)

        add(self.by_title.get(_title_key(norm), ()), "name")
        for ean in sorted(ean_codes(norm)):
            add(self.by_ean.get(ean, ()), "ean")
        unique_articles = set()
        for article in sorted(article_codes(norm)):
            ids = [i for i in self.by_article.get(article, ()) if enabled(i)]
            add(ids, "article")
            typed_article = [i for i in ids if same_type(kind, self.kinds[i])]
            if len(typed_article) == 1:
                unique_articles.update(typed_article)
        for name in semantic:
            add(self.by_name.get(product_text(name), ()), "semantic")

        terms = _terms(norm)
        lexical: dict[int, float] = defaultdict(float)
        for term in sorted(terms):
            for i in self.by_term.get(term, ()):
                if enabled(i):
                    lexical[i] += self.weight[term]
        denominator = sum(self.weight.get(term, 6.0) for term in sorted(terms)) or 1.0
        words_ranked = sorted(lexical, key=lambda i: (-lexical[i], len(self.terms[i] - terms), i))
        add(words_ranked[:_LEXICAL_LIMIT], "lexical")
        if kind:
            typed = [i for candidate_kind, ids in self.by_type.items() if same_type(kind, candidate_kind)
                     for i in ids if enabled(i)]
            typed.sort(key=lambda i: (-lexical.get(i, 0), len(self.terms[i] - terms), i))
            add(typed[:_LEXICAL_LIMIT], "type")

        identified = any(methods & {"name", "ean"} for methods in sources.values())
        has_specified_type = any(same_type(kind, self.kinds[i]) for i in sources)
        exclusion = None
        if not identified and (outside_type(norm) or (false_friend(norm) and not has_specified_type)):
            exclusion = "Назначение позиции вне ассортимента"
        elif protected_type(kind) and not identified and not has_specified_type:
            exclusion = "Нужен товар указанного типа и назначения. В прайсе он не найден"
        if exclusion and not for_evaluation:
            return Assessment(PROFILE_OUT, kind, exclusion)

        requested = specifications(norm, kind)
        ranked: list[tuple[tuple, Candidate]] = []
        for i, methods in sources.items():
            candidate_kind = self.kinds[i]
            typed = same_type(kind, candidate_kind)
            if not for_evaluation and kind and candidate_kind and not typed and "name" not in methods:
                # The same code can appear in the descriptions of related products.
                if not (methods & {"ean", "article"}):
                    continue
            coverage = lexical.get(i, 0) / denominator
            has_identity = bool(methods & {"name", "ean"} or i in unique_articles)
            if not (has_identity or typed or "semantic" in methods or coverage >= 0.55):
                continue
            specs = specifications(self.names[i], candidate_kind)
            differences = [label for label, values in requested.items()
                           if label in specs and not values.intersection(specs[label])]
            missing = [label for label in requested if label not in specs]
            if kind and candidate_kind and not typed:
                differences.append("тип товара")
            detailed = typed and coverage >= 0.9 and len(terms) >= 2
            if differences:
                status = SKU_CONFLICT
            elif "name" in methods and not uncertain:
                status = SKU_MATCH
            elif (has_identity or detailed) and not missing and not uncertain:
                status = SKU_MATCH
            else:
                status = SKU_REVIEW
            rank = (
                typed,
                "ean" in methods or "name" in methods,
                status != SKU_CONFLICT,
                status == SKU_MATCH,
                "article" in methods,
                coverage - 0.12 * len(missing) - 0.20 * len(differences),
                "semantic" in methods,
                -len(self.terms[i] - terms),
                -i,
            )
            ranked.append((rank, Candidate(self.skus[i], status, tuple(sorted(methods)),
                                           tuple(differences), tuple(missing))))
        ranked.sort(key=lambda item: item[0], reverse=True)
        best: list[Candidate] = []
        seen: set[tuple] = set()
        for _, candidate in ranked:
            name = product_text(candidate.sku.name)
            identity = (name, candidate.sku.ean, candidate.sku.sheet) if for_evaluation else (name,)
            if identity in seen:
                continue
            seen.add(identity)
            best.append(candidate)
            if len(best) == candidate_limit:
                break

        if exclusion:
            return Assessment(PROFILE_OUT, kind, exclusion, tuple(best))
        if not best:
            return Assessment(PROFILE_REVIEW, kind, "Для позиции не найден надёжный вариант в прайсе")
        if uncertain:
            return Assessment(PROFILE_REVIEW, kind, "По названию неясно назначение или исполнение", tuple(best))
        if has_specified_type or identified:
            return Assessment(PROFILE_FIT, kind, "В прайсе есть товар этого типа", tuple(best))
        return Assessment(PROFILE_REVIEW, kind, "Похожее название. Тип и назначение требуют уточнения", tuple(best))
