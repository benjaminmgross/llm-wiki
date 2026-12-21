"""Orchestrate one source through the ingest pipeline.

Pulls together the chunker, provider, plan parser, quote verifier, transaction,
and interactive UX into a single ``ingest_source`` entry point. The CLI handler
in ``cli.py`` is a thin shell around this function.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mdwiki.capture import CaptureError, capture_kind_for_source
from mdwiki.capture_candidates import active_rule_context, append_pinned_candidates
from mdwiki.chunker import MarkdownChunker
from mdwiki.cross_refs import (
    CrossRefMaterializationError,
    drop_unresolvable_cross_refs,
    has_inbound_link,
    link_new_pages,
    materialize_cross_refs,
    needs_inbound_link,
    repair_unresolved_page_links,
)
from mdwiki.discover import WIKI_DIR_NAME
from mdwiki.embedder import Embedder, get_default_embedder
from mdwiki.embeddings import deserialize, find_top_k, serialize
from mdwiki.index import build_index
from mdwiki.ingest_tool import INGEST_TOOL_CHOICE, INGEST_TOOL_DEFINITION
from mdwiki.llm import build_provider_from_config
from mdwiki.llm.anthropic import OutputTruncatedError
from mdwiki.llm.base import Message, Provider
from mdwiki.page_kinds import infer_kind_from_page_path
from mdwiki.plan import Plan, PlanValidationError, allowed_kinds_for_wiki, parse_plan, parse_plan_dict
from mdwiki.prompts import build_ingest_system_prompt, build_ingest_user_prompt
from mdwiki.quote import min_quote_words_for_wiki, quote_normalize_mode_for_wiki, verify_plan
from mdwiki.source_state import mark_source_failed
from mdwiki.state import connect
from mdwiki.transaction import IngestTransaction

CANDIDATES_PER_SECTION: int = 3
MAX_CANDIDATES_TOTAL: int = 8
MIN_CANDIDATE_SIMILARITY: float = 0.25


class IngestError(Exception):
    """Raised when ingest cannot proceed (unknown source, bad quotes, parse failure)."""


@dataclass(frozen=True)
class IngestResult:
    """Outcome of an ``ingest_source`` call."""

    source_id: str | None
    applied: bool
    message: str
    plan: Plan | None = None


def ingest_source(
    wiki_root: Path,
    source_id_or_path: str,
    *,
    yes: bool = False,
    provider: Provider | None = None,
    confirm: Callable[[Plan], bool] | None = None,
    max_tokens: int = 16000,
    embedder: Embedder | None = None,
    force: bool = False,
    plan_retries: int = 3,
) -> IngestResult:
    """Run the full ingest pipeline for one source.

    Parameters
    ----------
    wiki_root : Path
        Folder containing ``.mdwiki/``.
    source_id_or_path : str
        Either a 12-char source id (or unique prefix) or the original_path of a registered source.
    yes : bool, optional
        Skip the interactive confirmation; apply the plan if quotes verify.
    provider : Provider, optional
        Pre-built provider; defaults to one built from ``[llm]`` config.
    confirm : callable, optional
        Function that takes the parsed ``Plan`` and returns True to apply, False to abort.
        Used by tests; ignored if ``yes`` is True. Defaults to a terminal y/N prompt.
    max_tokens : int, optional
        Cap on LLM output tokens (default 4096).
    force : bool, optional
        Re-run ingest even if the source is already marked ``ingested``. Used
        by ``ingest_many(scope="all")`` to give ``--all`` true re-process
        semantics. Default ``False`` — already-ingested sources short-circuit.
    plan_retries : int, optional
        Number of corrective retries after recoverable LLM plan or quote
        validation failures. Defaults to three retries.

    Raises
    ------
    IngestError
        If the source is unknown, the LLM response is unparseable, or quote verification fails.
    """
    source_row = _resolve_source(wiki_root, source_id_or_path)
    from mdwiki.capture_effects import validate_capture_apply

    try:
        validate_capture_apply(wiki_root=wiki_root, source_id=source_row["id"])
    except CaptureError as exc:
        raise IngestError(str(exc)) from exc
    capture_kind = capture_kind_for_source(wiki_root=wiki_root, source_id=source_row["id"])
    if source_row["status"] == "ingested" and not force:
        return IngestResult(
            source_id=source_row["id"],
            applied=False,
            message=f"Source {source_row['original_path']} is already ingested. Run `mdwiki undo` first if you want to re-ingest.",
        )

    raw_path = wiki_root / source_row["raw_path"]
    try:
        chunker = MarkdownChunker(min_section_words=1)
        sections = _chunk_or_whole(raw_path, source_path=source_row["original_path"], chunker=chunker)
        section_ids = {s["section_id"] for s in sections}
        source_text = raw_path.read_text()
    except Exception as exc:
        raise IngestError(f"Source preparation failed: {exc}") from exc

    schema_text = (wiki_root / WIKI_DIR_NAME / "schema.md").read_text()
    recent_log = _recent_log_entries(wiki_root, limit=10)

    provider = provider or build_provider_from_config(wiki_root)
    embedder = embedder or get_default_embedder()
    try:
        section_vectors = [embedder.embed_text(s["content"]) for s in sections] if sections else []
        candidate_pages = _find_candidate_pages(wiki_root=wiki_root, section_vectors=section_vectors)
        user_prompt = build_ingest_user_prompt(
            source_path=source_row["original_path"],
            sections=sections,
            candidate_pages=candidate_pages,
            schema_text=schema_text,
            recent_log_entries=recent_log,
            standing_rules_text=active_rule_context(wiki_root=wiki_root),
            capture_kind=capture_kind,
        )
    except Exception as exc:
        raise IngestError(f"Source preparation failed: {exc}") from exc

    # Capability routing keeps orchestration independent of provider identity.
    # Protocol-style adapters predating capabilities default to free-form JSON.
    use_tool = getattr(provider, "supports_tool_use", False)
    system_prompt = build_ingest_system_prompt(
        allowed_kinds=allowed_kinds_for_wiki(wiki_root), use_tool=use_tool, capture_kind=capture_kind
    )
    messages = [Message(role="user", content=user_prompt)]
    plan: Plan | None = None
    last_plan_error: IngestError | None = None
    for attempt in range(plan_retries + 1):
        try:
            response = provider.complete(
                system=system_prompt,
                messages=messages,
                max_tokens=max_tokens,
                tools=[INGEST_TOOL_DEFINITION] if use_tool else None,
                tool_choice=INGEST_TOOL_CHOICE if use_tool else None,
            )
        except OutputTruncatedError as exc:
            raise IngestError(str(exc)) from exc

        try:
            if response.tool_input is not None:
                candidate_plan = parse_plan_dict(response.tool_input, allowed_kinds=allowed_kinds_for_wiki(wiki_root))
            else:
                candidate_plan = parse_plan(response.text, allowed_kinds=allowed_kinds_for_wiki(wiki_root))
            _reject_existing_new_page_paths(wiki_root=wiki_root, plan=candidate_plan)
            verification = verify_plan(
                candidate_plan,
                source_text=source_text,
                section_ids=section_ids,
                mode=quote_normalize_mode_for_wiki(wiki_root),
                min_quote_words=min_quote_words_for_wiki(wiki_root),
            )
            if not verification.valid:
                details = "\n  ".join(err.message for err in verification.errors)
                raise IngestError(f"Quote verification failed:\n  {details}")
            _validate_plan_coverage(plan=candidate_plan)
        except PlanValidationError as exc:
            last_plan_error = IngestError(f"LLM returned an unparseable plan: {exc}")
        except IngestError as exc:
            if not _is_recoverable_validation_error(exc):
                raise
            last_plan_error = exc
        else:
            plan = candidate_plan
            break

        if last_plan_error is None:
            raise IngestError("LLM returned an invalid ingest plan.")
        if attempt >= plan_retries:
            raise last_plan_error

        messages = [
            Message(role="user", content=user_prompt),
            Message(role="assistant", content=_response_summary_for_retry(response)),
            Message(role="user", content=_build_plan_retry_prompt(wiki_root=wiki_root, error=last_plan_error)),
        ]

    if plan is None:
        raise last_plan_error or IngestError("LLM did not return an ingest plan.")

    if not plan.is_empty() and not yes:
        chooser = confirm or _terminal_confirm
        if not chooser(plan):
            return IngestResult(
                source_id=source_row["id"],
                applied=False,
                message="rejected by user — no changes made",
                plan=plan,
            )

    return apply_ingest_plan(
        wiki_root,
        source_id=source_row["id"],
        original_path=source_row["original_path"],
        plan=plan,
        embedder=embedder,
    )


def apply_ingest_plan(
    wiki_root: Path,
    *,
    source_id: str,
    original_path: str,
    plan: Plan,
    embedder: Embedder | None,
    validate_locked: Callable[[], None] | None = None,
) -> IngestResult:
    """Apply one already-validated plan through the normal per-source transaction."""
    from mdwiki.capture_effects import apply_capture_effects, preserve_capture_metadata, validate_capture_apply

    if plan.is_empty():
        summary = f"{plan.verdict}: {original_path} — {plan.rationale}"
        with IngestTransaction(wiki_root=wiki_root, source_id=source_id, summary=summary) as tx:
            validate_capture_apply(wiki_root=wiki_root, source_id=source_id)
            if validate_locked is not None:
                validate_locked()
            apply_capture_effects(wiki_root=wiki_root, tx=tx, source_id=source_id)
        return IngestResult(
            source_id=source_id,
            applied=True,
            message=f"Verdict: {plan.verdict}. {plan.rationale} (no edits applied)",
            plan=plan,
        )

    plan, dropped_refs = drop_unresolvable_cross_refs(wiki_root=wiki_root, plan=plan)
    notes = [
        f"warning: dropped cross-ref {ref.from_page} -> {ref.to_page}: endpoint does not exist and is not written by this plan"
        for ref in dropped_refs
    ]
    summary = (
        f"ingest {original_path} → {len(plan.updates)} update(s), {len(plan.new_pages)} new page(s), {len(plan.cross_refs)} cross-ref(s)"
    )
    with IngestTransaction(wiki_root=wiki_root, source_id=source_id, summary=summary) as tx:
        validate_capture_apply(wiki_root=wiki_root, source_id=source_id)
        if validate_locked is not None:
            validate_locked()
        try:
            page_bodies = materialize_cross_refs(wiki_root=wiki_root, plan=plan)
        except CrossRefMaterializationError as exc:
            raise IngestError(str(exc)) from exc
        page_bodies = _repair_page_links(wiki_root=wiki_root, tx=tx, page_bodies=page_bodies, original_path=original_path)
        page_bodies = link_new_pages(wiki_root=wiki_root, plan=plan, page_bodies=page_bodies)
        notes.extend(
            f"warning: new page {new_page.path} has no page to link from; lint will report it as an orphan"
            for new_page in plan.new_pages
            if needs_inbound_link(new_page.path) and not has_inbound_link(page=new_page.path, plan=plan, page_bodies=page_bodies)
        )
        page_embeddings: dict[str, bytes] = {}
        new_page_kinds = {new_page.path: new_page.kind for new_page in plan.new_pages}
        explicit_write_targets = {*new_page_kinds, *(update.page for update in plan.updates)}
        touched_at = time.time()
        for page_path, content in page_bodies.items():
            target = wiki_root / page_path
            if target.is_file():
                content = preserve_capture_metadata(previous=target.read_text(), content=content)
            tx.write_file(wiki_root / page_path, content)
            if page_path not in explicit_write_targets:
                tx.upsert_page(
                    path=page_path,
                    kind=_infer_kind(page_path),
                    embedding=page_embeddings.get(page_path),
                    last_touched_at=touched_at,
                )
        _apply_pages_and_backrefs(tx=tx, plan=plan, embeddings=page_embeddings, source_id=source_id)
        try:
            warnings = apply_capture_effects(wiki_root=wiki_root, tx=tx, source_id=source_id)
        except CaptureError as exc:
            raise IngestError(str(exc)) from exc
        # Capture metadata and callouts may alter pages after their initial write.
        # Keep provider-path vectors consistent; native session apply remains inference-free.
        if embedder is not None:
            for page_path in page_bodies:
                tx.connection.execute(
                    "UPDATE pages SET embedding = ? WHERE path = ?",
                    (_embed_page(embedder, path=page_path, content=(wiki_root / page_path).read_text()), page_path),
                )
        tx.write_file(wiki_root / "wiki" / "index.md", build_index(wiki_root))

    notes.extend(warnings)
    return IngestResult(source_id=source_id, applied=True, message=summary + ("\n" + "\n".join(notes) if notes else ""), plan=plan)


def _embed_page(embedder: Embedder, *, path: str, content: str) -> bytes:
    """Create a page embedding while preserving per-source failure isolation."""
    try:
        return serialize(embedder.embed_text(content))
    except Exception as exc:
        raise IngestError(f"Page embedding failed for {path}: {exc}") from exc


def ingest_many(
    wiki_root: Path,
    scope: Literal["all", "pending"] = "pending",
    *,
    yes: bool = True,
    provider: Provider | None = None,
    embedder: Embedder | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    on_failure: Callable[[str, Exception], None] | None = None,
) -> list[IngestResult]:
    """Ingest every source in the chosen ``scope`` sequentially.

    Resilient: a failure on one source (quote verification, LLM truncation,
    transient network/API error) is collected as a returned ``IngestResult``
    with ``applied=False`` and processing continues with the next source.
    Each source is its own ``IngestTransaction`` — interrupting between
    sources is safe, and the recovery path is to re-run with ``scope="pending"``
    (sources whose tx never committed are still ``pending``). v1.0.0 does
    NOT carry a checkpoint file: on partial bulk runs, ``--pending`` is the
    resume mechanism.

    Parameters
    ----------
    scope : "all" | "pending"
        ``"pending"`` skips sources already marked ingested; ``"all"`` re-ingests
        every source — including those already marked ingested. Internally,
        ``scope="all"`` passes ``force=True`` to ``ingest_source`` so the
        per-source short-circuit on ``status == "ingested"`` is bypassed.
    yes : bool, optional
        Default ``True`` — bulk mode shouldn't prompt per source.
    on_progress : callable, optional
        Called as ``(index, total, original_path)`` before each source.
    on_failure : callable, optional
        Called as ``(original_path, exception)`` when a single ingest raises.
    """
    db_path = wiki_root / WIKI_DIR_NAME / "state.db"
    where = "" if scope == "all" else "WHERE status IN ('pending', 'failed')"
    with connect(db_path) as conn:
        retirement_filter = "NOT EXISTS (SELECT 1 FROM capture_state c WHERE c.source_id = sources.id AND c.retired_json IS NOT NULL)"
        where = f"{where} AND {retirement_filter}" if where else f"WHERE {retirement_filter}"
        rows = conn.execute(f"SELECT id, original_path FROM sources {where} ORDER BY original_path").fetchall()
    targets = [(row["id"], row["original_path"]) for row in rows]
    if not targets:
        return []

    if provider is None:
        provider = build_provider_from_config(wiki_root)
    if embedder is None:
        embedder = get_default_embedder()

    results: list[IngestResult] = []
    for index, (source_id, original_path) in enumerate(targets, start=1):
        if on_progress is not None:
            on_progress(index, len(targets), original_path)
        try:
            result = ingest_source(
                wiki_root,
                source_id,
                yes=yes,
                provider=provider,
                embedder=embedder,
                force=(scope == "all"),
            )
            results.append(result)
        except Exception as exc:
            # IngestError covers logical, per-source failures (bad quotes,
            # parse errors). The Anthropic subclasses cover SDK-level
            # transients that the SDK's max_retries already exhausted. Raw
            # httpx timeouts can still escape SDK streaming while consuming a
            # single response, so treat them as per-source failures too.
            # AuthenticationError, NotFoundError, PermissionDeniedError, and
            # BadRequestError are NOT caught here: those signal config or
            # request-shape problems (bad key, wrong model id, lacking
            # permission, malformed request) that will fail every subsequent
            # source identically — we let them propagate so the CLI can print
            # one clear error and exit.
            if not isinstance(exc, IngestError) and not provider.is_recoverable_error(exc):
                raise
            mark_source_failed(wiki_root, source_id, str(exc))
            if on_failure is not None:
                on_failure(original_path, exc)
            results.append(IngestResult(source_id=source_id, applied=False, message=f"failed: {exc}", plan=None))
    return results


def _resolve_source(wiki_root: Path, source_id_or_path: str, *, read_only: bool = False) -> dict[str, Any]:
    db_path = wiki_root / WIKI_DIR_NAME / "state.db"
    candidates = _candidate_paths(source_id_or_path, wiki_root=wiki_root)

    if read_only:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    else:
        conn = connect(db_path)
    with conn:
        for candidate in candidates:
            row = conn.execute(
                "SELECT id, original_path, raw_path, status FROM sources WHERE original_path = ?",
                (candidate,),
            ).fetchone()
            if row is not None:
                return dict(row)

        rows = conn.execute(
            "SELECT id, original_path, raw_path, status FROM sources WHERE id LIKE ?",
            (source_id_or_path + "%",),
        ).fetchall()
        if len(rows) == 1:
            return dict(rows[0])
        if len(rows) > 1:
            ambiguous = ", ".join(r["id"] for r in rows[:5])
            raise IngestError(f"Ambiguous prefix {source_id_or_path!r} matches {len(rows)} sources: {ambiguous}")

        suggestions = _suggest_sources(conn, query=source_id_or_path, limit=5)

    base_msg = f"Source {source_id_or_path!r} is not registered."
    if suggestions:
        listed = "\n  ".join(suggestions)
        raise IngestError(f"{base_msg} Did you mean one of:\n  {listed}\n\nRun `mdwiki status` to list all sources.")
    raise IngestError(f"{base_msg} Run `mdwiki status` to list known sources.")


def _candidate_paths(raw: str, *, wiki_root: Path) -> list[str]:
    """Generate normalized candidates to try against ``sources.original_path``."""
    if raw.startswith("capture://"):
        return [raw]
    seen: list[str] = []

    def add(value: str) -> None:
        if value and value not in seen:
            seen.append(value)

    add(raw)
    if raw.startswith("./"):
        add(raw[2:])
    if "\\ " in raw:
        unescaped = raw.replace("\\ ", " ")
        add(unescaped)
        if unescaped.startswith("./"):
            add(unescaped[2:])

    candidate_path = Path(seen[-1]) if seen else None
    if candidate_path is not None and candidate_path.is_file():
        try:
            rel = candidate_path.resolve().relative_to(wiki_root.resolve())
        except ValueError:
            rel = None
        if rel is not None:
            add(rel.as_posix())

    return seen


def _suggest_sources(conn: Any, *, query: str, limit: int) -> list[str]:
    """Return up to ``limit`` original_paths that share a token with the query."""
    tokens = [t for t in query.replace("\\ ", " ").replace("/", " ").split() if len(t) >= 2]
    if not tokens:
        return []
    where_parts = " OR ".join(["original_path LIKE ?"] * len(tokens))
    params = tuple(f"%{t}%" for t in tokens)
    rows = conn.execute(
        f"SELECT DISTINCT original_path FROM sources WHERE {where_parts} ORDER BY original_path LIMIT ?",
        (*params, limit),
    ).fetchall()
    return [row["original_path"] for row in rows]


def _chunk_or_whole(raw_path: Path, *, source_path: str, chunker: MarkdownChunker) -> list[dict[str, Any]]:
    sections = chunker.chunk_file(raw_path)
    if sections:
        rewritten: list[dict[str, Any]] = []
        for s in sections:
            d = dict(s)
            d["section_id"] = f"{source_path}/{s['heading']}"
            rewritten.append(d)
        return rewritten
    content = raw_path.read_text()
    return [
        {
            "section_id": source_path,
            "heading": "(whole file)",
            "content": content,
        }
    ]


def _repair_page_links(
    *, wiki_root: Path, tx: IngestTransaction, page_bodies: dict[str, str], original_path: str
) -> dict[str, str]:
    """Keep generated pages free of links to wiki paths that will not exist.

    A link copied from the source is mapped to the wiki page that cites the
    linked source most (by backref count), else reduced to its label.
    """

    def page_exists(path: str) -> bool:
        return path in page_bodies or (wiki_root / path).is_file()

    def page_for_source(linked_original_path: str) -> str | None:
        rows = tx.connection.execute(
            "SELECT b.page_path, COUNT(*) AS n FROM backrefs b JOIN sources s ON s.id = b.source_id "
            "WHERE s.original_path = ? GROUP BY b.page_path ORDER BY n DESC, b.page_path",
            (linked_original_path,),
        ).fetchall()
        return next((row["page_path"] for row in rows if page_exists(row["page_path"])), None)

    return {
        page_path: repair_unresolved_page_links(
            content,
            from_page=page_path,
            source_path=original_path,
            page_exists=page_exists,
            page_for_source=page_for_source,
        )
        for page_path, content in page_bodies.items()
    }


_COVERAGE_ERROR_PREFIX = "Plan coverage failed:"


def _validate_plan_coverage(*, plan: Plan) -> None:
    """Reject an ``ingest`` verdict that would leave a ``coverage-gap`` lint finding.

    The source is marked ingested on apply; if no claim cites it, it would be
    ingested with zero backrefs. A recoverable error lets the model cite the
    source or choose a non-ingest verdict, and exhausting retries marks the
    source failed so the next run retries it.
    """
    if plan.verdict == "ingest" and next(plan.all_claims(), None) is None:
        raise IngestError(
            f"{_COVERAGE_ERROR_PREFIX} verdict 'ingest' cites no source claims, so the source would be ingested with 0 backrefs. "
            "Cite the source from at least one update or new page, or return a non-ingest verdict."
        )


def _recent_log_entries(wiki_root: Path, *, limit: int) -> list[str]:
    log_path = wiki_root / "wiki" / "log.md"
    if not log_path.is_file():
        return []
    lines = [line.strip() for line in log_path.read_text().splitlines() if line.strip()]
    return lines[-limit:]


def _apply_pages_and_backrefs(*, tx: IngestTransaction, plan: Plan, embeddings: dict[str, bytes], source_id: str) -> None:
    """Insert/update planned pages and citation backrefs through undo-aware helpers."""
    now = time.time()
    for new_page in plan.new_pages:
        tx.upsert_page(path=new_page.path, kind=new_page.kind, embedding=embeddings.get(new_page.path), last_touched_at=now)
    for update in plan.updates:
        tx.upsert_page(
            path=update.page,
            kind=_infer_kind(update.page),
            embedding=embeddings.get(update.page),
            last_touched_at=now,
        )
    for update in plan.updates:
        for claim in update.claims:
            tx.insert_backref(page_path=update.page, source_id=source_id, section_anchor=claim.source_section_id, quote=claim.quote)
    for new_page in plan.new_pages:
        for claim in new_page.claims:
            tx.insert_backref(page_path=new_page.path, source_id=source_id, section_anchor=claim.source_section_id, quote=claim.quote)


def _find_candidate_pages(*, wiki_root: Path, section_vectors: list[list[float]]) -> list[dict[str, str]]:
    """ANN-search over ``pages.embedding`` to find pages most similar to the source's sections.

    Returns a list of ``{path, content}`` dicts, deduplicated, capped at
    ``MAX_CANDIDATES_TOTAL``. Empty when the wiki has no embedded pages yet
    (first ingest into a fresh wiki).
    """
    if not section_vectors:
        return []
    db_path = wiki_root / WIKI_DIR_NAME / "state.db"
    with connect(db_path) as conn:
        rows = conn.execute("SELECT path, embedding FROM pages WHERE embedding IS NOT NULL").fetchall()
    if not rows:
        return []
    page_vectors = {row["path"]: deserialize(row["embedding"]) for row in rows}

    accumulated: dict[str, float] = {}
    for vec in section_vectors:
        for path, score in find_top_k(vec, page_vectors, k=CANDIDATES_PER_SECTION, min_similarity=MIN_CANDIDATE_SIMILARITY):
            accumulated[path] = max(accumulated.get(path, 0.0), score)

    ranked_paths = sorted(accumulated, key=lambda p: accumulated[p], reverse=True)[:MAX_CANDIDATES_TOTAL]

    ranked_paths = append_pinned_candidates(wiki_root=wiki_root, query_vectors=section_vectors, selected_paths=ranked_paths)
    candidates: list[dict[str, str]] = []
    for path in ranked_paths:
        full = wiki_root / path
        if full.is_file():
            candidates.append({"path": path, "content": full.read_text()})
    return candidates


def _infer_kind(page_path: str) -> str:
    return infer_kind_from_page_path(page_path) or "concept"


def _reject_existing_new_page_paths(*, wiki_root: Path, plan: Plan) -> None:
    """Reject LLM plans that call an existing file a new page."""
    seen: set[str] = set()
    for new_page in plan.new_pages:
        if new_page.path in seen:
            raise IngestError(f"LLM proposed duplicate new page {new_page.path}.")
        seen.add(new_page.path)
        if (wiki_root / new_page.path).exists():
            raise IngestError(
                f"LLM proposed new page {new_page.path}, but that file already exists. The model must return an update for existing pages."
            )


def _is_recoverable_validation_error(exc: IngestError) -> bool:
    message = str(exc)
    return (
        ("LLM proposed new page" in message and "already exists" in message)
        or message.startswith("Quote verification failed:")
        or message.startswith(_COVERAGE_ERROR_PREFIX)
    )


def _response_summary_for_retry(response: Any) -> str:
    if response.tool_input is not None:
        return f"The previous submit_plan tool input was rejected:\n{response.tool_input!r}"
    text = response.text.strip()
    if len(text) > 4000:
        text = text[:4000] + "\n...[truncated]..."
    return f"The previous plan response was rejected:\n{text}"


def _build_plan_retry_prompt(*, wiki_root: Path, error: IngestError) -> str:
    error_text = str(error)
    parts = [
        "Validation failed for the previous ingest plan.",
        "",
        f"Error: {error_text}",
        "",
        "Return a complete corrected plan now.",
        "- `updates`, `new_pages`, and `cross_refs` must be arrays, even when empty.",
        "- If a target wiki page already exists, use `updates[]`, not `new_pages[]`.",
        "- For every `updates[]` entry, `content` must be the COMPLETE revised page content.",
        "- Preserve existing page content unless the source justifies changing it.",
        "- Keep all quotes copied verbatim from the current source.",
    ]
    conflicts = _existing_new_page_conflicts_from_error(wiki_root=wiki_root, error_text=error_text)
    if conflicts:
        parts.append("")
        parts.append("# Existing page content for paths you must update instead of recreate")
        for path, content in conflicts:
            parts.append(f"## {path}")
            parts.append(content)
    return "\n".join(parts)


def _existing_new_page_conflicts_from_error(*, wiki_root: Path, error_text: str) -> list[tuple[str, str]]:
    marker = "LLM proposed new page "
    if marker not in error_text:
        return []
    rest = error_text.split(marker, 1)[1]
    path = rest.split(",", 1)[0].strip()
    if not path.startswith("wiki/"):
        return []
    full_path = wiki_root / path
    if not full_path.is_file():
        return []
    content = full_path.read_text()
    if len(content) > 8000:
        content = content[:8000] + "\n...[truncated]..."
    return [(path, content)]


def _terminal_confirm(plan: Plan) -> bool:
    print(f"\nLLM proposes: verdict={plan.verdict}")
    print(f"  rationale: {plan.rationale}")
    print(f"  {len(plan.updates)} update(s), {len(plan.new_pages)} new page(s), {len(plan.cross_refs)} cross-ref(s)")
    for new_page in plan.new_pages:
        print(f"  + new {new_page.kind}: {new_page.path} ({len(new_page.claims)} claim(s))")
    for update in plan.updates:
        print(f"  ~ update: {update.page} ({len(update.claims)} claim(s))")
    answer = input("\nApply? [y/N] ").strip().lower()
    return answer == "y"
