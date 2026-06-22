"""RAG composer — retrieve → assemble → generate → cite → grounding check.

Per the Evaluation Methodology Rule, the grounding criterion is:
`len(citations) > 0` is required when `answer` is not the empty-
retrieval sentinel. Every cited `chunk_id` must correspond to a
chunk in the top-`k` retrieved from Weaviate.

The generator call uses `do_sample=False` so retrieval and metric
reproducibility hold across runs.
"""
import re
from typing import Tuple

PROMPT_TEMPLATE = """\
You are answering a recipe question. Use ONLY the numbered sources below.
Cite each claim with the source number in square brackets, e.g. [1].
If the sources do not contain the answer, say: I cannot answer this from the available sources.

Sources:
{sources}

Question: {question}
Answer:"""

SENTINEL = "I cannot answer this from the available sources"
CITATION_PATTERN = re.compile(r"\[(\d+)\]")


def assemble_prompt(question: str, chunks: list[dict]) -> Tuple[str, dict[int, dict]]:
    """Number the retrieved chunks 1..k and substitute into the prompt template.

    Returns (prompt_str, {citation_index: chunk_dict}).
    """
    #  walk the chunks list, build numbered source lines, and call
    #       PROMPT_TEMPLATE.format(...). Return the prompt string and the
    #       index→chunk mapping. Index starts at 1, not 0.
    source_lines = []
    numbered = {}
    for idx, chunk in enumerate(chunks, start=1):
        source_lines.append(f"[{idx}] {chunk['text']}")
        numbered[idx] = chunk
    sources_text = "\n".join(source_lines)
    prompt_str = PROMPT_TEMPLATE.format(sources=sources_text, question=question)
    return prompt_str, numbered


def extract_citations(answer: str, numbered: dict[int, dict]) -> list[dict]:
    """Pull [N]-style markers from `answer` and resolve to retrieved chunks.

    Each return value is shaped {"chunk_id": int, "score": float}. Only
    indices that are present in `numbered` are returned; duplicates are
    de-duplicated.
    """
    # iterate CITATION_PATTERN.finditer(answer), look up each index
    #       in `numbered`, and emit one {"chunk_id", "score"} dict per
    #       unique index that maps to a real retrieved chunk.
    valid_citations = []
    seen_chunk_ids = set()

    matches = CITATION_PATTERN.findall(answer)
    for m in matches:
        idx = int(m)
        if idx in numbered:
            chunk = numbered[idx]
            chunk_id = chunk.get("chunk_id")
            if chunk_id not in seen_chunk_ids:
                seen_chunk_ids.add(chunk_id)
                dist = chunk.get("_additional", {}).get("distance", 0.0)
                score = max(0.0, min(1.0, 1.0 - dist))
                valid_citations.append({"chunk_id": chunk_id, "score": score})

    return valid_citations


def compose_rag(question: str, embedder, weaviate_client, generator, k: int = 4) -> dict:
    """Run the four-stage RAG pipeline.

    Returns a dict {"answer": str, "citations": list[dict], "confidence": float}.

    Grounding contract:
    - If Weaviate returns zero chunks → return SENTINEL with citations=[]
      and confidence=0.0.
    - If the generator returns text with no resolvable citation
      markers → also return SENTINEL with citations=[] and
      confidence=0.0. (This is the "refuse rather than hallucinate"
      rule the autograder enforces.)
    """
    # 
    # 1. Encode `question` with `embedder` and query Weaviate via
    #    `with_near_vector` for top-k chunks (the Weaviate class is
    #    `vectorizer=none`, so `with_near_text` would fail at runtime).
    # 2. If retrieved == [], return the sentinel-shaped dict.
    # 3. assemble_prompt(question, retrieved) → (prompt, numbered).
    # 4. Run the generator with do_sample=False and max_new_tokens=256.
    # 5. extract_citations(raw, numbered).
    # 6. If no citations resolved → return the sentinel-shaped dict.
    # 7. confidence = mean(citation scores), clipped to [0, 1].
    # 8. Return {"answer": raw, "citations": citations, "confidence": confidence}.
    vector = embedder.encode(question).tolist()

    res = (
        weaviate_client.query.get("Chunk", ["text", "chunk_id"])
        .with_near_vector({"vector": vector})
        .with_additional(["distance"])
        .with_limit(k)
        .do()
    )

    try:
        chunks = res["data"]["Get"]["Chunk"]
    except (KeyError, TypeError):
        chunks = []

    if not chunks:
        return {"answer": SENTINEL, "citations": [], "confidence": 0.0}

    prompt_str, numbered = assemble_prompt(question, chunks)

    raw_answer = generator(prompt_str, max_new_tokens=256, do_sample=False)
    if isinstance(raw_answer, list) and raw_answer:
        raw_answer = raw_answer[0].get("generated_text", "")

    citations = extract_citations(raw_answer, numbered)

    if not citations:
        return {"answer": SENTINEL, "citations": [], "confidence": 0.0}

    total_score = sum(c["score"] for c in citations)
    confidence = total_score / len(citations)

    return {
        "answer": raw_answer,
        "citations": citations,
        "confidence": confidence
    }
