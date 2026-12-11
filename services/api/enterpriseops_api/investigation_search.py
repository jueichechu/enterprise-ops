"""Lexical retrieval from the synthetic sources assigned to an investigation."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from .approval_api import Credential, _proposal_view, _session
from .workflow_intake import RunScope


class SearchHit(BaseModel):
    origin: Literal["synthetic"] = "synthetic"
    source_ref: str
    source_kind: Literal["incident", "runbook"]
    source_version: str
    title: str
    excerpt: str


def search(cursor, scope: RunScope, action_id: UUID, query: str) -> list[SearchHit]:
    # Normalize user text to lexemes first. User-supplied punctuation is never a query operator.
    rows = cursor.execute("""
        WITH query AS (
            SELECT to_tsquery('simple', string_agg(quote_literal(term), ' | ')) AS terms
              FROM unnest(tsvector_to_array(to_tsvector('english', %s))) AS term
        )
        SELECT source_ref, source_kind, source_version, title,
               ts_headline('english', body, query.terms,
                   'StartSel="", StopSel="", MinWords=12, MaxWords=45, MaxFragments=1')
          FROM enterpriseops_workflow.investigation_sources s CROSS JOIN query
         WHERE (tenant_id, environment, run_id, action_id) = (%s,%s,%s,%s)
           AND s.terms @@ query.terms
         ORDER BY ts_rank(s.terms, query.terms) DESC, source_ref COLLATE "C"
         LIMIT 5""", (query, *scope.key, action_id)).fetchall()
    return [SearchHit(source_ref=ref, source_kind=kind, source_version=version, title=title, excerpt=excerpt)
            for ref, kind, version, title, excerpt in rows]


def create_search_router(dsn: str):
    router = APIRouter()

    @router.get("/v1/approval-runs/{run_id}/proposals/{action_id}/search", operation_id="searchInvestigationSources")
    def lookup(run_id: UUID, action_id: UUID, q: Annotated[str, Query(min_length=1, max_length=300)],
               credentials: Credential, response: Response) -> list[SearchHit]:
        with _session(dsn, run_id, credentials) as (cursor, session):
            _proposal_view(cursor, session, action_id)
            hits = search(cursor, session.scope, action_id, q)
        response.headers["Cache-Control"] = "no-store"
        return hits

    return router
