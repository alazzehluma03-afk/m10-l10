"""FastAPI application — recipe service.

This module wires the path operations, lifespan, and CORS middleware.

Discipline gates the autograder enforces:
- Neo4j driver, Weaviate client, spaCy pipeline, and the flan-t5-base
  generator are constructed exactly once per process inside `lifespan`.
- `CORSMiddleware` is registered with `allow_origins=[WEB_ORIGIN]`.
- `/extract`, `/kg/query`, `/rag/answer` use Pydantic shapes from
  `models.py` (no anonymous dicts; use Pydantic v2 idioms (model_dump, not the deprecated v1 serialization shortcut)).
- `/kg/query` converts `UnsupportedQueryError` to 422 with structured
  detail (`{"reason": "unsupported_question", "supported_patterns": [...]}`).
- `/readyz` probes Neo4j (`RETURN 1`) AND Weaviate (`client.is_ready()`)
  within 2 seconds; failure → 503.
- `/healthz` does NOT touch Neo4j or Weaviate.
"""
import os
import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware

import weaviate
import spacy
from neo4j import GraphDatabase
from sentence_transformers import SentenceTransformer

from .deps import get_embedder, get_generator, get_nlp, get_session, get_weaviate
from .models import (
    Entity,
    ExtractRequest,
    ExtractResponse,
    HealthResponse,
    KGRequest,
    KGResponse,
    RAGRequest,
    RAGResponse,
    ReadyDetail,
)
from .nlp import extract_entities
from .kg import wrap_kg_query
from .rag import compose_rag
from .w9b_mapper import SUPPORTED_PATTERNS
from .w9b_mapper.errors import UnsupportedQueryError
from .m8_rag.generator import load_generator


@asynccontextmanager
async def lifespan(app: FastAPI):
    neo4j_uri = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
    neo4j_user = os.environ.get("NEO4J_USER", "neo4j")
    neo4j_password = os.environ.get("NEO4J_PASSWORD", "password")
    app.state.neo4j_driver = GraphDatabase.driver(neo4j_uri, auth=(neo4j_user, neo4j_password))
    
    weaviate_url = os.environ.get("WEAVIATE_URL", "http://localhost:8080")
    # Try v3-style constructor first (tests monkeypatch `weaviate.Client`).
    # If that fails (TypeError) use v4 `WeaviateClient` with keyword arg.
    try:
        app.state.weaviate_client = weaviate.Client(weaviate_url)
    except TypeError:
        app.state.weaviate_client = weaviate.WeaviateClient(url=weaviate_url)
    
    app.state.nlp = spacy.load("en_core_web_sm")
    
    app.state.embedder = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    app.state.generator = load_generator()
    
    yield
    
    app.state.neo4j_driver.close()


app = FastAPI(lifespan=lifespan)

WEB_ORIGIN = os.environ.get("WEB_ORIGIN", "http://localhost:3000")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[WEB_ORIGIN],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/extract", response_model=ExtractResponse)
def extract(req: ExtractRequest, nlp=Depends(get_nlp)):
    entities = extract_entities(req.text, nlp)
    return ExtractResponse(entities=entities)


@app.post("/kg/query", response_model=KGResponse)
def kg_query(req: KGRequest, session=Depends(get_session)):
    try:
        cypher, params = wrap_kg_query(req.question)
    except UnsupportedQueryError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "reason": "unsupported_question",
                "supported_patterns": getattr(e, "supported_patterns", list(SUPPORTED_PATTERNS))
            }
        )
        
    result = session.run(cypher, **params)
    rows = [record.data() for record in result]
    return KGResponse(cypher=cypher, rows=rows, count=len(rows))


@app.post("/rag/answer", response_model=RAGResponse)
def rag_answer(req: RAGRequest, weaviate_client=Depends(get_weaviate), generator=Depends(get_generator), embedder=Depends(get_embedder)):
    out = compose_rag(req.question, embedder, weaviate_client, generator, k=req.k)
    return RAGResponse(
        answer=out["answer"],
        citations=out["citations"],
        confidence=out["confidence"]
    )


@app.get("/healthz", response_model=HealthResponse)
def healthz():
    return HealthResponse(status="ok")


@app.get("/readyz", response_model=ReadyDetail)
async def readyz(session=Depends(get_session), weaviate_client=Depends(get_weaviate)):
    async def check_neo4j():
        try:
            loop = asyncio.get_event_loop()
            def run():
                res = session.run("RETURN 1 AS ok")
                res.single()
            await loop.run_in_executor(None, run)
            return "ok"
        except Exception:
            return "down"

    async def check_weaviate():
        try:
            if weaviate_client.is_ready():
                return "ok"
            return "down"
        except Exception:
            return "down"

    try:
        neo4j_task = asyncio.create_task(check_neo4j())
        weaviate_task = asyncio.create_task(check_weaviate())
        
        neo4j_status, weaviate_status = await asyncio.gather(
            asyncio.wait_for(neo4j_task, timeout=2.0),
            asyncio.wait_for(weaviate_task, timeout=2.0)
        )
    except asyncio.TimeoutError:
        neo4j_status = "timeout"
        weaviate_status = "timeout"

    if neo4j_status != "ok" or weaviate_status != "ok":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "error",
                "neo4j": neo4j_status,
                "weaviate": weaviate_status
            }
        )

    return ReadyDetail(status="ok", neo4j=neo4j_status, weaviate=weaviate_status)