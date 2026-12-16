"""Retrieve versioned sources assigned to an investigation."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import AwareDatetime, BaseModel, Field
from psycopg.types.json import Jsonb

from enterpriseops_api.approvals.approval_api import Credential, _proposal_view, _session, approval_error
from enterpriseops_api.retrieval.embeddings import MODEL_ID, SentenceEncoder
from enterpriseops_api.workflows.workflow_intake import RunScope


class Citation(BaseModel):
    source_ref: str = Field(min_length=1, max_length=1024)
    source_version: str = Field(pattern="^[0-9a-f]{64}$")


class SearchHit(Citation):
    origin: Literal["synthetic", "bigquery", "gcs"] = "synthetic"
    source_updated_at: AwareDatetime | None = None
    source_kind: Literal["incident", "runbook"]
    title: str
    excerpt: str


def search(cursor, scope: RunScope, action_id: UUID, query: str) -> list[SearchHit]:
    # Normalize user text to lexemes first. User-supplied punctuation is never a query operator.
    rows = cursor.execute("""
        WITH query AS (
            SELECT to_tsquery('simple', string_agg(quote_literal(term), ' | ')) AS terms
              FROM unnest(tsvector_to_array(to_tsvector('english', %s))) AS term
        )
        SELECT source_ref, source_kind, source_version, origin, source_updated_at, title,
               ts_headline('english', body, query.terms,
                   'StartSel="", StopSel="", MinWords=12, MaxWords=45, MaxFragments=1')
          FROM enterpriseops_workflow.investigation_sources s CROSS JOIN query
         WHERE (tenant_id, environment, run_id, action_id) = (%s,%s,%s,%s)
           AND s.terms @@ query.terms
         ORDER BY ts_rank(s.terms, query.terms) DESC, source_ref COLLATE "C"
         LIMIT 5""", (query, *scope.key, action_id)).fetchall()
    return [SearchHit(source_ref=ref, source_kind=kind, source_version=version, origin=origin, source_updated_at=updated,
                      title=title, excerpt=excerpt)
            for ref, kind, version, origin, updated, title, excerpt in rows]


def vector_search(cursor, scope, action_id, query, encoder):
    # Materialize the authorized corpus before computing distances; incomplete versions fail closed.
    rows = cursor.execute("""
        WITH scoped AS MATERIALIZED (
            SELECT s.source_ref, s.source_kind, s.source_version, s.origin, s.source_updated_at, s.title, left(s.body, 320) AS excerpt, v.embedding
              FROM enterpriseops_workflow.investigation_sources s
              LEFT JOIN (SELECT * FROM enterpriseops_workflow.investigation_vectors WHERE model_id=%s) v
                USING (tenant_id, environment, run_id, action_id, source_ref, source_version)
             WHERE (s.tenant_id,s.environment,s.run_id,s.action_id)=(%s,%s,%s,%s)
        )
        SELECT source_ref, source_kind, source_version, origin, source_updated_at, title, excerpt,
               bool_and(embedding IS NOT NULL) OVER () AS complete
          FROM scoped
         ORDER BY embedding OPERATOR(public.<=>) %s::public.vector, source_ref COLLATE "C"
         LIMIT 5""", (MODEL_ID, *scope.key, action_id, encoder.encode(query))).fetchall()
    if any(not row[7] for row in rows):
        raise approval_error(503, "The vector index is incomplete for this investigation.")
    return [SearchHit(source_ref=ref, source_kind=kind, source_version=version, origin=origin, source_updated_at=updated,
                      title=title, excerpt=excerpt)
            for ref, kind, version, origin, updated, title, excerpt, _ in rows]


class EvidenceAnswer(BaseModel):
    incident: SearchHit | None
    runbook: SearchHit | None
    method: Literal["lexical", "hybrid"]


def cited_answer(cursor, scope, action_id, query, encoder):
    # Serialize with index publication so evidence from different snapshots cannot be paired.
    cursor.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))", (str(action_id),))
    lexical = search(cursor, scope, action_id, query)
    semantic = vector_search(cursor, scope, action_id, query, encoder) if encoder else []
    ranks = {hit.source_ref: rank for rank, hit in enumerate(semantic, 1)}
    candidates = {}
    for rank, hit in enumerate(lexical, 1):
        # Require a lexical match. A vector-only nearest neighbor can be unrelated.
        score = 1 / (60 + rank)
        if hit.source_ref in ranks:
            score += 1 / (60 + ranks[hit.source_ref])
        if hit.source_kind not in candidates or score > candidates[hit.source_kind][0]:
            candidates[hit.source_kind] = (score, hit)
    return EvidenceAnswer(incident=candidates["incident"][1] if "incident" in candidates else None,
                          runbook=candidates["runbook"][1] if "runbook" in candidates else None,
                          method="hybrid" if encoder else "lexical")


def require_snapshot(cursor, scope, action_id):
    pending = cursor.execute("""SELECT 1 FROM enterpriseops_workflow.source_refreshes
        WHERE (tenant_id,environment,run_id,action_id)=(%s,%s,%s,%s) AND completed_at IS NULL""",
        (*scope.key, action_id)).fetchone()
    if pending:
        raise approval_error(503, "Source refresh incomplete.")


def create_search_router(dsn: str, encoder: SentenceEncoder | None = None):
    router = APIRouter()

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/search", operation_id="searchInvestigationSources")
    def lookup(run_id: UUID, action_id: UUID, q: Annotated[str, Query(min_length=1, max_length=300)],
               credentials: Credential, response: Response, method: Literal["lexical", "vector", "auto"] = "lexical") -> list[SearchHit]:
        with _session(dsn, run_id, credentials) as (cursor, session):
            _proposal_view(cursor, session, action_id)
            require_snapshot(cursor, session.scope, action_id)
            if method == "auto":
                method = "vector" if encoder is not None else "lexical"
            if method == "vector":
                if encoder is None:
                    raise approval_error(503, "Vector search is not configured.")
                hits = vector_search(cursor, session.scope, action_id, q, encoder)
            else:
                hits = search(cursor, session.scope, action_id, q)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Retrieval-Method"] = method
        return hits

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/search/answer")
    def answer(run_id: UUID, action_id: UUID, q: Annotated[str, Query(min_length=1, max_length=300)],
               credentials: Credential, response: Response) -> EvidenceAnswer:
        with _session(dsn, run_id, credentials) as (cursor, session):
            _proposal_view(cursor, session, action_id)
            result = cited_answer(cursor, session.scope, action_id, q, encoder)
            require_snapshot(cursor, session.scope, action_id)
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.post("/v1/approval-runs/{run_id}/proposals/{action_id}/search/citations")
    def resolve(run_id: UUID, action_id: UUID, citations: Annotated[list[Citation], Field(max_length=5)],
                credentials: Credential, response: Response) -> list[Citation]:
        with _session(dsn, run_id, credentials) as (cursor, session):
            _proposal_view(cursor, session, action_id)
            rows = cursor.execute("""SELECT s.source_ref, s.source_version
                FROM enterpriseops_workflow.investigation_sources s
                JOIN jsonb_to_recordset(%s) AS requested(source_ref text, source_version text)
                  USING (source_ref, source_version)
                WHERE (s.tenant_id,s.environment,s.run_id,s.action_id)=(%s,%s,%s,%s)""",
                (Jsonb([c.model_dump() for c in citations]), *session.scope.key, action_id)).fetchall()
        visible = set(rows)
        response.headers["Cache-Control"] = "no-store"
        return [c for c in citations if (c.source_ref, c.source_version) in visible]

    return router
