"""Hybrid reranking of model-derived candidates; no encoder fallback."""
from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from itertools import product

from .embeddings import cosine

STOP_WORDS = {
    "хочу", "хотим", "хочется", "мне", "пожалуйста", "посоветуй", "порекомендуй",
    "найди", "подбери", "предложи", "что", "нибудь", "какое", "какие", "можно",
    "есть", "съесть", "заказать", "попробовать", "к", "с", "со", "и", "в", "на",
    "для", "по", "у", "около", "рядом", "недалеко", "ближайший", "обед", "ужин",
    "завтрак", "еда", "еды", "блюдо", "блюда", "ресторан", "рестораны", "руб",
    "рублей", "рубля", "ккал", "бюджет", "до", "от", "не", "без", "очень",
    "острый", "острое", "острая", "неострое", "неострый", "острых", "грамм",
    "калорий", "калории", "i", "want", "would", "like", "please", "recommend",
    "find", "near", "nearby", "a", "the", "with", "and", "for", "to", "some",
    "food", "meal", "lunch", "dinner", "breakfast", "restaurant", "rub", "kcal",
    "without", "not", "spicy", "mild", "under", "budget",
}
NEGATIONS = {"без", "не", "исключая", "without", "except", "not"}
HYBRID_RANKING = "cosine_plus_explicit_name_tag_bonus"
COMPONENT_RANKING = "component_coverage_then_cosine_plus_explicit_name_tag_bonus"
COMPONENT_SEPARATOR = re.compile(r"\s+(?:и|and|\+)\s+", re.IGNORECASE)
AMBIGUOUS_COMPONENT = re.compile(r"\b(?:или|либо|но|кроме|без|не|исключая|безо|or|nor|but|except|without|not)\b", re.IGNORECASE)
MEAL_LIMIT_TAIL = re.compile(
    r"(?:[.!?;,:]\s+|\s+)(?:(?:для каждого|на вс[её]|оба блюда|вместе|общий бюджет|бюджет)\s+)?"
    r"(?:(?:не\s+(?:дороже|больше|менее)|до|от|максимум|минимум|under|at\s+most)\s+|бюджет\s*[:=]\s*)"
    r"[0-9]+(?:[ .\u00a0][0-9]{3})*(?:[.,][0-9]+)?\s*(?:₽|руб(?:лей|ля)?\.?|р\.|ккал|kcal|rub|г(?:\b|рамм\b))",
    re.IGNORECASE,
)
COMPONENT_LEAD = re.compile(
    r"^(?:(?:в одном ресторане|я хочу|мы хотим|хочу|хочется|собери|найди|подбери|предложи|посоветуй|"
    r"пожалуйста|вместе|порцию|порция|одну порцию|по порции|please|find|recommend)\b[\s,!:]*)+",
    re.IGNORECASE,
)
TITLE_PREPOSITIONS = {"с", "со", "из", "в", "на", "под", "по", "к", "от", "для", "of", "with", "in", "on"}
ADJECTIVE_END = re.compile(r"(?:ый|ий|ой|ая|яя|ое|ее|ые|ие|ых|их|ую|юю|ного|ечной|ных|ном|ским)$")


def explicit_components(query):
    """Recognize two or three simple positive conjuncts, leaving other requests alone."""
    cutoff = MEAL_LIMIT_TAIL.search(query)
    if cutoff:
        tail = query[cutoff.start():]
        # The supported suffix only narrows the text sent for matching. The original
        # query and caller's filters are still used when ranking and validating results.
        remaining = MEAL_LIMIT_TAIL.sub(" ", tail)
        remaining = re.sub(r"\b(?:и|белка|жиров|углеводов|вместе|and)\b|[\s,.!?:;]", "", remaining, flags=re.I)
        if remaining:
            return ()
        query = query[:cutoff.start()]
    if AMBIGUOUS_COMPONENT.search(query):
        return ()
    parts = tuple(COMPONENT_LEAD.sub("", part).strip(" ,.!?;:") for part in COMPONENT_SEPARATOR.split(query))
    if (not 2 <= len(parts) <= 3 or any(not part or len(part) > 100 or re.search(r"[\d,.;!?/:]", part) for part in parts)
            or len({tuple(tokens(part)) for part in parts}) != len(parts)):
        return ()
    return parts


def title_head(value):
    head = []
    for word in tokens(value):
        if word in TITLE_PREPOSITIONS:
            break
        if word not in STOP_WORDS and not ADJECTIVE_END.search(word):
            head.append(stem(word))
    return set(head)


def cover_component_rows(ranked, parts, vectors, constraints, limit):
    """Reserve one compatible choice per conjunct and keep original scores on every row."""
    head_terms = [title_head(part) for part in parts]
    if not all(head_terms) or any(left & right for index, left in enumerate(head_terms) for right in head_terms[index + 1:]):
        return ranked[:limit], set()
    target = tuple(tokens(" ".join(parts)))
    by_restaurant = defaultdict(lambda: [[] for _ in parts])
    for row in ranked:
        _, _, _, item, restaurant = row
        if tuple(word for word in tokens(item.name) if word not in {"и", "and"}) == target:
            # A single menu item matches the whole product name.
            return ranked[:limit], set()
        title_terms = title_head(item.name)
        for index, (part, vector) in enumerate(zip(parts, vectors)):
            if head_terms[index] & title_terms:
                score, _ = ranking(part, item, cosine(item.embedding, vector))
                by_restaurant[restaurant.id][index].append((score, row))

    best = None
    calorie_ceiling = Decimal(str(constraints.max_calories_kcal)) if constraints.max_calories_kcal is not None else None
    for choices in by_restaurant.values():
        if not all(choices):
            continue
        # Keep the strongest options and a cheap option for constrained meals.
        candidates = []
        for group in choices:
            ordered = sorted(group, key=lambda entry: (-entry[0], entry[1][3].id))
            shortlist = ordered[:6]
            if constraints.budget_minor is not None:
                shortlist.append(min(ordered, key=lambda entry: entry[1][3].price_minor))
            if calorie_ceiling is not None:
                shortlist.append(min(ordered, key=lambda entry: entry[1][3].nutrition["calories_kcal"]))
            bucket = {entry[1][3].id: entry for entry in shortlist}
            candidates.append(bucket.values())
        for group in product(*candidates):
            items = [entry[1][3] for entry in group]
            ids = tuple(item.id for item in items)
            if len(set(ids)) != len(items):
                continue
            if constraints.budget_minor is not None and sum(item.price_minor for item in items) > constraints.budget_minor:
                continue
            if calorie_ceiling is not None and sum(Decimal(str(item.nutrition["calories_kcal"])) for item in items) > calorie_ceiling:
                continue
            key = (-sum(entry[0] for entry in group), ids)
            if best is None or key < best[0]:
                best = (key, group)
    if best is None:
        return ranked[:limit], set()
    chosen = [entry[1] for entry in best[1]]
    chosen_ids = {row[3].id for row in chosen}
    return [*chosen, *(row for row in ranked if row[3].id not in chosen_ids)][:limit], chosen_ids


def tokens(text):
    return re.findall(r"[^\W\d_]+", text.casefold().replace("ё", "е"), re.UNICODE)


def stem(token):
    """Small explicit inflection normalization, not a semantic synonym model."""
    if re.fullmatch(r"[а-я]+", token):
        for ending in ("ами", "ями", "ого", "ему", "ому", "ах", "ях", "ов", "ев", "ой", "ей", "ые", "ый", "ая", "ое", "ы", "и", "а", "я", "у", "ю"):
            if token.endswith(ending) and len(token) - len(ending) >= 4:
                return token[:-len(ending)]
    if re.fullmatch(r"[a-z]+", token) and token.endswith("s") and len(token) >= 5:
        return token[:-1]
    return token


def intent_terms(query):
    terms = []
    negated_next = False
    for token in tokens(query):
        if token in NEGATIONS:
            negated_next = True
            continue
        if negated_next:
            negated_next = False
            continue
        if token not in STOP_WORDS and len(token) >= 3 and token not in terms:
            terms.append(token)
    return terms


def semantic_query(query):
    # Remove only conversational lead-ins; keep constraints and dish modifiers.
    normalized = query.strip()
    normalized = re.sub(r"^(?:(?:я\s+)?(?:хочу|пожалуйста|посоветуй|порекомендуй|найди|подбери|предложи)\b[\s,!:]*)+", "", normalized, flags=re.I)
    return normalized or query


def lexical_signals(query, item):
    terms = intent_terms(query)
    name_tokens = {stem(x) for x in tokens(item.name)}
    tag_tokens = {stem(x) for x in tokens(" ".join(item.tags or []))}
    name_matches = [x for x in terms if stem(x) in name_tokens]
    tag_matches = [x for x in terms if stem(x) in tag_tokens]
    bonus = (0.55 + 0.15 * len(name_matches)/len(terms)) if name_matches else 0.0
    if tag_matches:
        bonus += 0.15 * len(tag_matches)/len(terms)
    return bonus, list(dict.fromkeys(name_matches + tag_matches))


def ranking(query, item, cosine_similarity):
    bonus, matches = lexical_signals(query, item)
    return max(0.0, cosine_similarity) + bonus, matches
