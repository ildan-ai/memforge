"""memory-dedup sends a large catalog to the model in several prompts. Notes are compared
locally by the words they share, and the likely pairs are packed into prompts, so that each
likely pair is in at least one prompt together. A pair that shares few words is never put
together on purpose and can be missed.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

NEIGHBOURS = 2
MIN_SCORE = 0.12


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) >= 3}


def _score(i: int, j: int, tokens: list[set[str]], weights: dict[str, float]) -> float:
    shared = tokens[i] & tokens[j]
    union = tokens[i] | tokens[j]
    total = sum(weights[t] for t in union)
    if total == 0:
        return 0.0
    return sum(weights[t] for t in shared) / total


def _candidate_pairs(
    tokens: list[set[str]],
    weights: dict[str, float],
    df: Counter[str],
) -> list[tuple[int, int]]:
    n = len(tokens)
    max_df = max(20, n // 20)
    index: dict[str, list[int]] = defaultdict(list)
    for i, words in enumerate(tokens):
        for token in words:
            if 2 <= df[token] <= max_df:
                index[token].append(i)
    best: dict[tuple[int, int], float] = {}
    for i, words in enumerate(tokens):
        candidates = {j for token in words for j in index.get(token, ()) if j != i}
        ranked = sorted(
            ((_score(i, j, tokens, weights), j) for j in candidates),
            key=lambda item: (-item[0], item[1]),
        )
        for score, j in ranked[:NEIGHBOURS]:
            if score >= MIN_SCORE:
                best.setdefault((min(i, j), max(i, j)), score)
    return sorted(best, key=lambda pair: (-best[pair], pair))


def plan_batches(lines: list[str], texts: list[str], max_chars: int) -> list[list[int]]:
    if not lines:
        return []
    sizes = [len(line) + 1 for line in lines]
    if sum(sizes) <= max_chars:
        return [list(range(len(lines)))]

    tokens = [_tokens(text) for text in texts]
    df = Counter(token for words in tokens for token in words)
    n = len(lines)
    weights = {token: math.log(1 + n / count) for token, count in df.items()}
    pairs = _candidate_pairs(tokens, weights, df)

    batches: list[set[int]] = []
    batch_sizes: list[int] = []
    where: dict[int, list[int]] = defaultdict(list)

    for i, j in pairs:
        i_batches = where.get(i, [])
        j_batches = where.get(j, [])
        if set(i_batches) & set(j_batches):
            continue
        placed = False
        for b in sorted(set(i_batches) | set(j_batches)):
            other = j if b in i_batches else i
            if batch_sizes[b] + sizes[other] <= max_chars:
                batches[b].add(other)
                batch_sizes[b] += sizes[other]
                where[other].append(b)
                placed = True
                break
        if placed:
            continue
        if batches:
            missing = [entry for entry in (i, j) if entry not in batches[-1]]
            if batch_sizes[-1] + sum(sizes[entry] for entry in missing) <= max_chars:
                for entry in missing:
                    batches[-1].add(entry)
                    batch_sizes[-1] += sizes[entry]
                    where[entry].append(len(batches) - 1)
                continue
        new_batch = len(batches)
        batches.append({i, j})
        batch_sizes.append(sizes[i] + sizes[j])
        where[i].append(new_batch)
        where[j].append(new_batch)

    return [sorted(batch) for batch in batches]
