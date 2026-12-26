"""Gold sets per collection: typical questions with the document that answers them, and how well
the search finds that document.

A gold set is the acceptance measure of a collection. Each entry is a question and one or more
expected documents, named as the ingester names them in the payload field `source` (or the end
of it: `handbook/travel.pdf` matches the expected `travel.pdf`). A run asks the search server
every question with the person's rights (`app.core.search_server`) and reports

* **Hit@k**: the share of questions whose expected document is among the first k hits;
* **MRR**: the mean of 1/rank of the first hit from an expected document (0 when none of the
  hits searched is one), over the first `SEARCH_DEPTH` hits;
* **Recall@k**: the mean share of a question's expected documents among the first k hits. It
  differs from Hit@k where a question names several documents;
* **nDCG@k**: how high the expected documents come within the first k hits, against the best
  order there could be. Each document counts once, at the first hit from it.

A run keeps what it was measured under (`setup`: the questions as a digest, the embedding model
and the points of the collection, hybrid or dense, reranked or not), so that two runs can be
told apart. Where the questions are the same, a run is compared with the one before: how many
questions came better or worse, and what of the setup changed in between.

The sets live in the manager's own storage, one file per collection under
`$PAPAIA_CONFIG_DIR/manager/rag-eval/`, written whole and atomically, with the history of the
last `MAX_RUNS` runs. A run keeps the rank of each question, never a hit's text: the history
says how well the search did, not what it returned. The same evaluation serves the tuning
wizard (`app.core.rag_tuning`), which runs it against a sandbox collection.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.search_server import Hit, SearchRefused
from app.i18n import gettext as _

FORMAT_VERSION = 1
MAX_ITEMS = 100
MAX_EXPECTED = 5
MAX_QUESTION = 500
MAX_EXPECTED_LENGTH = 500
MAX_RUNS = 50
DEFAULT_K = 5
MAX_K = 20
# Hits asked per question: MRR looks exactly this deep; a run asks for k when k is larger.
SEARCH_DEPTH = 10
# What two runs may differ in besides the questions, in the order shown.
SETUP_FIELDS = ("embedding_model", "mode", "reranked", "points", "route_class")
MAX_FILE_BYTES = 2 * 1024 * 1024

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,254}")
_lock = threading.Lock()

# collection, question, limit -> hits
Search = Callable[[str, str, int], Awaitable[list[Hit]]]


class GoldSetError(ValueError):
    """A gold set that cannot be stored as given."""


@dataclass(frozen=True)
class GoldItem:
    question: str
    expected: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"question": self.question, "expected": list(self.expected)}


@dataclass(frozen=True)
class ItemResult:
    question: str
    expected: tuple[str, ...]
    # The rank of the first hit from an expected document, None when none came back.
    rank: int | None
    # The documents of the first hits, to show what came instead.
    found: tuple[str, ...]
    error: str = ""
    # The rank of the first hit from each expected document that came back, ascending.
    ranks: tuple[int, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "expected": list(self.expected),
            "rank": self.rank,
            "found": list(self.found),
            "error": self.error,
        }


@dataclass(frozen=True)
class Metrics:
    k: int
    questions: int
    hits: int
    hit_at_k: float
    mrr: float
    errors: int
    recall_at_k: float = 0.0
    ndcg_at_k: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "questions": self.questions,
            "hits": self.hits,
            "hit_at_k": self.hit_at_k,
            "mrr": self.mrr,
            "errors": self.errors,
            "recall_at_k": self.recall_at_k,
            "ndcg_at_k": self.ndcg_at_k,
        }


def valid_name(collection: str) -> bool:
    """A collection name that can name a file of its own here (no path, no leading dot)."""
    return bool(_NAME.fullmatch(collection)) and collection not in (".", "..")


def eval_dir(config_dir: str) -> Path:
    return Path(config_dir) / "manager" / "rag-eval"


def _file(config_dir: str, collection: str) -> Path:
    if not valid_name(collection):
        raise GoldSetError(_("Not a valid collection name."))
    return eval_dir(config_dir) / f"{collection}.json"


def _clean(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit]


def parse_items(raw: Iterable[Mapping[str, Any]]) -> tuple[GoldItem, ...]:
    """Questions and expected documents as entered; blank rows are dropped."""
    items: list[GoldItem] = []
    for entry in raw:
        question = _clean(entry.get("question"), MAX_QUESTION + 1)
        expected_raw = entry.get("expected")
        if isinstance(expected_raw, str):
            expected_raw = [expected_raw]
        expected = tuple(
            dict.fromkeys(
                value
                for value in (_clean(e, MAX_EXPECTED_LENGTH + 1) for e in expected_raw or [])
                if value
            )
        )
        if not question and not expected:
            continue
        if not question:
            raise GoldSetError(_("Every row needs a question."))
        if len(question) > MAX_QUESTION:
            raise GoldSetError(
                _("A question is at most %(max)s characters long.") % {"max": MAX_QUESTION}
            )
        if any(len(value) > MAX_EXPECTED_LENGTH for value in expected):
            raise GoldSetError(
                _("A document name is at most %(max)s characters long.")
                % {"max": MAX_EXPECTED_LENGTH}
            )
        if len(expected) > MAX_EXPECTED:
            raise GoldSetError(
                _("A question names at most %(max)s expected documents.") % {"max": MAX_EXPECTED}
            )
        items.append(GoldItem(question, expected))
    if len(items) > MAX_ITEMS:
        raise GoldSetError(_("A gold set holds at most %(max)s questions.") % {"max": MAX_ITEMS})
    return tuple(items)


def _list(data: Mapping[str, Any], key: str) -> list[Any]:
    value = data.get(key)
    return value if isinstance(value, list) else []


def _read(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    if len(raw) > MAX_FILE_BYTES:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) and data.get("version") == FORMAT_VERSION else {}


def _write(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load(config_dir: str, collection: str) -> dict[str, Any]:
    """The gold set of a collection and its runs, newest run first; empty when there is none."""
    data = _read(_file(config_dir, collection))
    items = _list(data, "items")
    runs = [run for run in _list(data, "runs") if isinstance(run, dict)][:MAX_RUNS]
    try:
        parsed = parse_items(item for item in items if isinstance(item, dict))
    except GoldSetError:
        parsed = ()
    return {
        "collection": collection,
        "items": [item.as_dict() for item in parsed],
        "updated_at": data.get("updated_at"),
        "updated_by": data.get("updated_by"),
        "runs": [
            {**run, "compared": compare(run, runs[i + 1] if i + 1 < len(runs) else None)}
            for i, run in enumerate(runs)
        ],
    }


def items_of(config_dir: str, collection: str) -> tuple[GoldItem, ...]:
    return parse_items(load(config_dir, collection)["items"])


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def save_items(
    config_dir: str, collection: str, items: Sequence[GoldItem], *, by: str
) -> dict[str, Any]:
    path = _file(config_dir, collection)
    with _lock:
        data = _read(path)
        runs = _list(data, "runs")
        _write(
            path,
            {
                "version": FORMAT_VERSION,
                "collection": collection,
                "items": [item.as_dict() for item in items],
                "updated_at": _now(),
                "updated_by": by,
                "runs": runs[:MAX_RUNS],
            },
        )
    return load(config_dir, collection)


def record_run(
    config_dir: str,
    collection: str,
    metrics: Metrics,
    results: Sequence[ItemResult],
    *,
    by: str,
    route_class: str | None,
    setup: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Add a run to the history (newest first, the oldest beyond MAX_RUNS dropped) and return
    it as `load` shows it."""
    path = _file(config_dir, collection)
    run = {
        "at": _now(),
        "by": by,
        "route_class": route_class,
        **metrics.as_dict(),
        "ranks": [result.rank for result in results],
        "setup": {**(setup or {}), "questions": questions_digest(results)},
    }
    with _lock:
        data = _read(path)
        runs = _list(data, "runs")
        data = {
            "version": FORMAT_VERSION,
            "collection": collection,
            "items": _list(data, "items"),
            "updated_at": data.get("updated_at"),
            "updated_by": data.get("updated_by"),
            "runs": [run, *runs][:MAX_RUNS],
        }
        _write(path, data)
    return {**run, "compared": compare(run, next((r for r in runs if isinstance(r, dict)), None))}


def questions_digest(results: Sequence[ItemResult]) -> str:
    """The questions and expected documents of a run in their order, as a short digest."""
    text = json.dumps([[r.question, list(r.expected)] for r in results], ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _shallow(rank: Any, depth: int) -> float:
    """A rank within the depth both runs look at; anything else is a miss."""
    return rank if isinstance(rank, int) and rank <= depth else math.inf


def _common_depth(run: Mapping[str, Any], before: Mapping[str, Any]) -> int:
    """How far down both runs looked: a run asks for SEARCH_DEPTH hits, or `k` if that is
    more."""
    ks = [k if isinstance(k, int) else SEARCH_DEPTH for k in (run.get("k"), before.get("k"))]
    return max(SEARCH_DEPTH, min(ks))


def _setup(run: Mapping[str, Any]) -> dict[str, Any]:
    setup = run.get("setup")
    return {
        **(setup if isinstance(setup, dict) else {}),
        "route_class": run.get("route_class"),
    }


def compare(run: Mapping[str, Any], before: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The questions that came better and worse than in the run before, and what of the setup
    changed; None when the two cannot be compared (other questions, refused questions, a run
    of a manager that recorded no setup)."""
    if before is None or run.get("errors") or before.get("errors"):
        return None
    now, then = _setup(run), _setup(before)
    if not now.get("questions") or now.get("questions") != then.get("questions"):
        return None
    depth = _common_depth(run, before)
    pairs = [
        (_shallow(a, depth), _shallow(b, depth))
        for a, b in zip(_list(run, "ranks"), _list(before, "ranks"), strict=False)
    ]
    return {
        "better": sum(1 for a, b in pairs if a < b),
        "worse": sum(1 for a, b in pairs if a > b),
        "changed": [name for name in SETUP_FIELDS if now.get(name) != then.get(name)],
    }


def _normal(value: str) -> str:
    return value.strip().replace("\\", "/").strip("/").casefold()


def matches(source: str, expected: str) -> bool:
    """Whether a hit's `source` is the expected document: the same path, or ending in it."""
    have, want = _normal(source), _normal(expected)
    if not have or not want:
        return False
    return have == want or have.endswith("/" + want)


def rank_of(hits: Sequence[Hit], expected: Sequence[str]) -> int | None:
    for position, hit in enumerate(hits, start=1):
        if any(matches(hit.source, want) for want in expected):
            return position
    return None


def ranks_of(hits: Sequence[Hit], expected: Sequence[str]) -> tuple[int, ...]:
    """The rank of the first hit from each expected document that came back. A hit stands for
    one document only, so that two names for the same one do not count twice at one rank."""
    open_ = list(expected)
    ranks: list[int] = []
    for position, hit in enumerate(hits, start=1):
        want = next((name for name in open_ if matches(hit.source, name)), None)
        if want is not None:
            open_.remove(want)
            ranks.append(position)
    return tuple(ranks)


def _gain(rank: int) -> float:
    return 1.0 / math.log2(rank + 1)


def _ndcg(result: ItemResult, k: int) -> float:
    best = sum(_gain(rank) for rank in range(1, min(len(result.expected), k) + 1))
    return sum(_gain(rank) for rank in result.ranks if rank <= k) / best


def metrics_of(results: Sequence[ItemResult], k: int) -> Metrics:
    """The metrics over the questions that could be asked; an error counts as a miss."""
    asked = [result for result in results if result.expected]
    count = len(asked)
    hits = sum(1 for result in asked if result.rank is not None and result.rank <= k)
    reciprocal = sum(
        1.0 / result.rank
        for result in asked
        if result.rank is not None and result.rank <= SEARCH_DEPTH
    )
    recall = sum(
        sum(1 for rank in result.ranks if rank <= k) / len(result.expected) for result in asked
    )
    ndcg = sum(_ndcg(result, k) for result in asked)
    return Metrics(
        k=k,
        questions=count,
        hits=hits,
        hit_at_k=round(hits / count, 4) if count else 0.0,
        mrr=round(reciprocal / count, 4) if count else 0.0,
        errors=sum(1 for result in results if result.error),
        recall_at_k=round(recall / count, 4) if count else 0.0,
        ndcg_at_k=round(ndcg / count, 4) if count else 0.0,
    )


async def evaluate(
    search: Search,
    collection: str,
    items: Sequence[GoldItem],
    *,
    depth: int = SEARCH_DEPTH,
) -> list[ItemResult]:
    """Ask every question of a gold set and note where the expected document came.

    A question the server refuses is a miss with the refusal's code; a server that cannot be
    asked at all ends the run (`SearchUnavailable` propagates).
    """
    results: list[ItemResult] = []
    for item in items:
        try:
            hits = await search(collection, item.question, depth)
        except SearchRefused as exc:
            results.append(ItemResult(item.question, item.expected, None, (), exc.code))
            continue
        results.append(
            ItemResult(
                item.question,
                item.expected,
                rank_of(hits, item.expected),
                tuple(hit.source for hit in hits[:5]),
                ranks=ranks_of(hits, item.expected),
            )
        )
    return results
