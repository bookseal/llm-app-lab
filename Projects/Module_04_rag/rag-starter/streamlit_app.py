"""Streamlit chat UI for the FAA RAG contest — chat + champion retrieval + meta/sources.

Serves the SAME champion retrieval as the Flask backend (harness.retrieval +
indexer CHAMPION_* constants + the self-describing index.meta.json), but calls
Anthropic directly so later stages can stream natively and we never edit app.py.

Run from rag-starter/:  streamlit run streamlit_app.py

[E1] SYSTEM_PROMPT is copied here TEMPORARILY. Importing app.py would fire its
module-level side effects (load_index, Anthropic(), Flask). Once the output
session extracts the prompt to backend/prompts.py, replace the constant below
with:  from prompts import SYSTEM_PROMPT
"""
import pickle
import re
import os
import time
from html import escape
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

# Community Cloud stores values in st.secrets rather than process environment.
# Set provider/model before importing llm, since llm reads them at import time.
for _setting_name in ("LLM_PROVIDER", "LLM_MODEL"):
    try:
        _setting_value = st.secrets.get(_setting_name)
    except Exception:
        _setting_value = None  # no local secrets.toml is fine
    if _setting_value:
        os.environ[_setting_name] = str(_setting_value)

import llm
from indexer import (
    CHAMPION_K,
    CHAMPION_CHUNKER,
    CHAMPION_METHOD,
    DEFAULT_MODEL,
    build_index,
    embed,
    load_index,
    load_index_embed_model,
)
from harness.retrieval import build_bm25, format_context, retrieve, select_context

# Model + pricing now come from llm.py, so $LLM_PROVIDER swaps the generation
# backend (anthropic / deepseek / glm / gemini / groq / openrouter / ollama)
# without editing a single call site here.
MODEL = llm.MODEL
MAX_TOKENS = 1024
AVATARS = {"user": "🧑", "assistant": "🛩️"}

# Pricing lives with the provider registry (llm.PROVIDERS) — the same model id can
# be billed differently depending on who serves it, so price follows the provider.

# Empty-state example questions (from CONTEST.md practice set) — one click to ask.
EXAMPLES = [
    # Multi-part question that spans Part 71 (designations) + Part 91 (operating rules):
    # single-shot under-covers it, agentic recovers the rest — the sharpest side-by-side.
    "make a table covering all airspace classes",
    "What are the fuel-reserve requirements for VFR flight, day versus night?",
    "How do operating requirements differ between Class B and Class C airspace?",
]

# [E1 TEMP] verbatim copy of backend/app.py SYSTEM_PROMPT. Swap for an import once
# backend/prompts.py exists so the output session's prompt edits flow in for free.
SYSTEM_PROMPT = """You are a helpful assistant that answers questions using ONLY the \
sources provided in the CONTEXT block of each message.

Rules:
- Base every statement strictly on the provided context. Do not use outside knowledge, \
and do not guess or infer beyond what the sources state.
- Cite each factual claim with a bracketed source number, e.g. [1] or [2][3], using the \
numbers shown in the context. Place the citation immediately after the claim it supports.
- Only use citation numbers that appear in the context. Never invent a number.
- If the context does not contain enough information to answer, say so explicitly \
(e.g. "The provided sources don't contain an answer to that.") and do not fabricate one.
- If only part of the question is supported, answer that part and clearly state what the \
sources do not cover.
- When you first use an acronym or abbreviation, spell it out once — e.g., \
"VFR (Visual Flight Rules)"."""


@st.cache_resource
def get_index():
    """Load the champion index once per process, mirroring app.py.

    Returns (index, embed_model, bm25). embed_model comes from the index's own
    index.meta.json (A1 single source of truth) so queries use the SAME model the
    vectors were built with. A dimension probe fails loud on mismatch — the
    "no error, meaningless results" trap A1 guards against. BM25 is built once and
    only when the champion method needs it (pure-vector champions skip it).
    """
    index = load_index()
    embed_model = load_index_embed_model()
    probe_dim = len(embed(["dimension probe"], embed_model, is_query=True)[0])
    if probe_dim != len(index[0]["embedding"]):
        raise RuntimeError(
            f"embed model {embed_model!r} is {probe_dim}-dim but index is "
            f"{len(index[0]['embedding'])}-dim — rebuild the index or fix the model."
        )
    bm25 = build_bm25(index) if CHAMPION_METHOD in ("bm25", "hybrid") else None
    return index, embed_model, bm25


def available_models() -> list[str]:
    """Embed models with an index on disk, or a lighter fallback to build.

    Lets the sidebar offer a live model switch: each model needs its own index
    (its vectors), so we build one file per model and pick between them. The
    deployment checkout intentionally excludes generated index pickles; when no
    index is present, it uses tracked FAA Markdown and MiniLM to fit the free
    Community Cloud memory tier. An existing champion index remains selectable.
    """
    models = sorted(p.stem.split(".", 1)[1] for p in
                    Path(__file__).parent.glob("index.*.pkl"))
    return models or [DEFAULT_MODEL]


@st.cache_resource
def get_index_for(model: str):
    """Load the prebuilt index for `model` from index.<model>.pkl (cached per model).

    Query with the SAME model the vectors were built with (A1). A dimension probe
    fails loud on mismatch. BM25 only when the champion method needs it.
    """
    index_path = Path(__file__).parent / f"index.{model}.pkl"
    if index_path.exists():
        with index_path.open("rb") as f:
            index = pickle.load(f)
    elif model == DEFAULT_MODEL:
        # Generated pickles and metadata are deliberately not committed. On a
        # clean cloud checkout, build a smaller deployment index in memory from
        # tracked Markdown. This may slow the first launch during model download.
        index = build_index(CHAMPION_CHUNKER, DEFAULT_MODEL)
    else:
        raise FileNotFoundError(f"No prebuilt index for embedding model {model!r}.")
    probe_dim = len(embed(["dimension probe"], model, is_query=True)[0])
    if probe_dim != len(index[0]["embedding"]):
        raise RuntimeError(
            f"embed model {model!r} is {probe_dim}-dim but its index is "
            f"{len(index[0]['embedding'])}-dim — rebuild index.{model}.pkl."
        )
    bm25 = build_bm25(index) if CHAMPION_METHOD in ("bm25", "hybrid") else None
    return index, bm25


@st.cache_resource
def get_client():
    key_env = llm.CONFIG["key_env"]
    secret_key = None
    if key_env:
        try:
            secret_key = st.secrets.get(key_env)
        except Exception:
            # Local runs may not have a secrets.toml; llm.get_client() then
            # falls back to the usual environment variable / .env lookup.
            pass
    return llm.get_client(api_key=secret_key)


def _cost_usd(model: str, tin: int, tout: int) -> float:
    pin, pout = llm.price_for(model)
    return tin / 1e6 * pin + tout / 1e6 * pout


def _empty_answer_fallback_model() -> str | None:
    """One free OpenRouter router retry is available only for an empty answer."""
    if llm.PROVIDER == "openrouter":
        return "openrouter/free"
    return None


def _response_text(resp) -> str:
    return "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")


def _citation_label(hit: dict) -> str:
    """'§91.151 (Part 91)' for FAA chunks; fall back to the source filename."""
    section, part = hit.get("section"), hit.get("part")
    if section and part:
        return f"{section} (Part {part.removeprefix('part')})"
    return hit.get("source", "source")


def _cited(answer_text: str, hits: list[dict]) -> list[dict]:
    """Parse the [n] markers the answer actually used, mapped to their hit.

    Citations appear in order of first use and are RENUMBERED 1..N. The model cites
    retrieval indices, so a valid answer can read [4]…[1]…[5] (out of order, with
    gaps); renumbering by first appearance makes the reader see [1][2][3]. Each entry
    keeps `old` (the retrieval index) so _format_answer can remap the answer's markers.
    Inlined (not imported from app.py) to avoid that module's import-time side effects.
    """
    order, remap = [], {}
    for old in (int(m) for m in re.findall(r"\[(\d+)\]", answer_text)):
        if old in remap or not (1 <= old <= len(hits)):
            continue
        remap[old] = len(order) + 1
        order.append(old)
    out = []
    for old in order:
        h = hits[old - 1]
        out.append({"n": remap[old], "old": old, "label": _citation_label(h),
                    "section": h.get("section"), "text": h.get("text", "")})
    return out


def _looks_like_refusal(text: str) -> bool:
    """True if the answer explicitly declined for lack of grounding (per SYSTEM_PROMPT).

    Lets us show the out-of-scope card only on real refusals, not on any answer
    that merely happens to omit [n] markers.
    """
    low = text.lower()
    return "don't contain" in low or "do not contain" in low or "provided sources" in low


_FOLLOWUP_CUES = ("what about", "how about", "what if", "and ", "then ", "also ",
                  "at night", "during the day", "그럼", "그러면", "밤에", "낮에")


def _is_followup(text: str) -> bool:
    """True if `text` reads like a BARE follow-up that needs the prior question's topic.

    A bare follow-up ("what about at night?") has no subject words of its own, so its
    search must inherit the previous question's topic. But a full standalone question
    does NOT — blindly prepending an unrelated prior question pollutes the embedding.
    (A "Class B/C airspace" prefix once buried a fuel-reserve question, retrieving
    airspace §§ instead of §91.151 → a false "out of scope".) Heuristic, no API call:
    short (≤5 words) OR opens with a follow-up cue.
    """
    low = text.lower().strip()
    return len(low.split()) <= 5 or low.startswith(_FOLLOWUP_CUES)


_SECTION_RE = re.compile(r"§\s?\d+\.\d+(?:\([a-z0-9]+\))*")


def _ecfr_url(section: str | None) -> str | None:
    """Current eCFR URL for comparing a section with the indexed 2025 edition."""
    m = re.search(r"\d+\.\d+", section or "")
    return f"https://www.ecfr.gov/current/title-14/section-{m.group(0)}" if m else None


def _colorize(text: str) -> str:
    """Tint § references terracotta (Streamlit's SAFE :orange colorizer — no raw HTML on
    model output). The current eCFR comparison link lives next to each source card, not
    inline, so the answer stays readable while citations stay authoritative.
    """
    return _SECTION_RE.sub(lambda m: f":orange[{m.group(0)}]", text)


_STOP = {
    "the", "a", "an", "and", "or", "of", "for", "to", "in", "on", "at", "by", "with",
    "is", "are", "be", "as", "that", "this", "it", "its", "from", "what", "which",
    "how", "when", "where", "who", "do", "does", "did", "must", "may", "can", "shall",
    "not", "no", "any", "each", "under", "within", "between", "than", "then", "you",
    "your", "about", "requirements", "required", "require",
}


def _bold_numbers(text: str) -> str:
    """Bold standalone numeric values (30 minutes, 40 hours, 150 NM) so the key figures
    pop, while leaving § section refs like 91.151 alone (skip digits touching a dot)."""
    return re.sub(r"(?<![\d.§])\b\d+\b(?!\.\d)", lambda m: f"**{m.group(0)}**", text)


def _highlight(text: str, query: str) -> str:
    """Bold the passage's numeric values, then highlight the ONE sentence most relevant
    to the question (most distinct query keywords) — not every keyword occurrence, which
    scatters the highlight over common words ("pilot") and hides the point. Streamlit-safe
    :orange-background; skipped if the sentence contains ']' (would break the directive).
    """
    text = _bold_numbers(text)
    words = {w for w in re.findall(r"[A-Za-z]{3,}", (query or "").lower()) if w not in _STOP}
    if not words:
        return text
    sentences = re.split(r"(?<=[.;])\s+", text)
    best_score, best = max(((sum(w in s.lower() for w in words), s) for s in sentences),
                           key=lambda x: x[0], default=(0, ""))
    if best_score == 0 or not best.strip() or "]" in best:
        return text
    return text.replace(best, f":orange-background[{best.strip()}]", 1)


def _format_answer(text: str, citations: list[dict]) -> str:
    """Renumber the answer's [n] markers to match the 1..N source cards and expand
    each to `[n] §xxx` (cited clause visible inline), then tint the § references.
    Markers with no matching citation stay as-is. Safe markdown, no raw HTML.
    """
    remap = {c["old"]: (c["n"], c.get("section")) for c in citations}

    def sub(m):
        old = int(m.group(1))
        if old not in remap:
            return m.group(0)
        new, section = remap[old]
        return f"[{new}] {section}" if section else f"[{new}]"

    return _colorize(re.sub(r"\[(\d+)\]", sub, text))


def stream_answer(question, hits, placeholder, history):
    """Stream the answer into `placeholder` token-by-token; return (text, meta).

    Raw tokens render live with a cursor for perceived speed; the caller swaps in
    the formatted answer (§ tint + [n] labels) once the text is complete. Usage/cost
    come from the final message — the "meta arrives at the end" contract (①) that
    stages 1-2 were built around, which is why streaming drops in without reshaping
    the message. `format_context` is the shared numbering helper app.py uses too.

    `history` is the prior turns as plain Q/A text. Only the CURRENT turn carries a
    CONTEXT block (freshly retrieved) — past contexts are NOT replayed, or every
    follow-up would resend 5 chunks and blow up input tokens (E2 / Cost 15).
    """
    user_content = f"CONTEXT:\n{format_context(hits)}\n\nQUESTION:\n{question}"
    messages = history + [{"role": "user", "content": user_content}]
    full = ""
    with get_client().messages.stream(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=messages,
    ) as stream:
        for chunk in stream.text_stream:
            full += chunk
            placeholder.markdown(full + " ▌")
        final = stream.get_final_message()
    meta = {
        "model": final.model,
        "tokens_in": final.usage.input_tokens,
        "tokens_out": final.usage.output_tokens,
        "cost_usd": _cost_usd(final.model, final.usage.input_tokens, final.usage.output_tokens),
        "method": CHAMPION_METHOD,
        "k": CHAMPION_K,
    }
    return full, meta


# ── Agentic mode (model-driven multi-search) ─────────────────────────────────
# Ported from harness/agent_rag.py to reuse the already-loaded index/model/client
# (importing app.py would fire its module-level side effects). The model calls
# search_cfr as many times as it needs (capped) so a multi-part question — whose
# parts live in different Parts (airspace ops in Part 91, designations in Part 71)
# — can be recovered by a second/third search the single-shot path can't issue.
_MAX_SEARCHES = 3
_MAX_TURNS = _MAX_SEARCHES + 1  # one request per search, then one forced final answer
SEARCH_TOOL = {
    "name": "search_cfr",
    "description": (
        "Search the 14 CFR corpus for passages relevant to a query. Returns numbered "
        "passages [n] you must cite. Call it MULTIPLE times with different queries to "
        "cover every part of a multi-topic question — e.g. airspace OPERATING rules are "
        "in Part 91 (§91.131 Class B, §91.130 Class C), NOT the Part 71 designation "
        "sections. Search again with a refined query until the results cover the question."
    ),
    "input_schema": {"type": "object",
                     "properties": {"query": {"type": "string", "description": "search query"}},
                     "required": ["query"]},
}
AGENTIC_SYSTEM = SYSTEM_PROMPT + (
    "\n\nYou have a search_cfr tool. Search BEFORE answering, and issue extra searches "
    "(different queries) until you have every part the question needs. Then answer from "
    "the search results only, citing [n].")

# Shown live in the agentic column so viewers can see WHAT the loop does while it runs.
AGENTIC_LOOP_SRC = '''for _turn in range(MAX_SEARCHES + 1):
    can_search = searches < MAX_SEARCHES
    tools = [search_cfr] if can_search else None
    resp = claude.create(tools=tools, messages=msgs)
    if resp.stop_reason != "tool_use":         # final turn has no tools
        return resp.text
    for call in resp.tool_calls:
        hits = select_context(retrieve(call.query))
        registry += hits; searches += 1         # remember for [n] citations
        msgs += tool_result(hits)                # next round, or forced final answer'''


def agentic_answer(question, index, embed_model, bm25, step):
    """Model-driven RAG: the model issues search_cfr calls (capped) then answers.

    Returns (text, meta, registry). `registry` is every retrieved window across all
    searches, GLOBAL-indexed so [n] resolves; `step` logs one process line per search.
    """
    client = get_client()
    messages = [{"role": "user", "content": question}]
    registry, tin, tout, searches = [], 0, 0, 0
    llm_seconds = 0.0
    models, providers, finish_reasons = [], [], []
    for _turn in range(_MAX_TURNS):
        can_search = searches < _MAX_SEARCHES
        step(f"🧠 round {_turn + 1}: " +
             ("asking the model what to search next…" if can_search else
              "search budget reached; asking for the final answer…"))
        started = time.perf_counter()
        system = AGENTIC_SYSTEM
        if not can_search:
            system += ("\n\nThe search budget is exhausted and no search tool is available. "
                       "Write the final answer now using the passages already returned. "
                       "Cite each supported claim with its [n] passage marker.")
        resp = client.messages.create(
            model=MODEL, max_tokens=900, system=system,
            tools=[SEARCH_TOOL] if can_search else None, messages=messages)
        llm_seconds += time.perf_counter() - started
        models.append(resp.model)
        if getattr(resp, "provider", None):
            providers.append(resp.provider)
        if getattr(resp, "finish_reason", None) or resp.stop_reason:
            finish_reasons.append(getattr(resp, "finish_reason", None) or resp.stop_reason)
        tin += resp.usage.input_tokens
        tout += resp.usage.output_tokens
        if resp.stop_reason != "tool_use":
            text = "".join(b.text for b in resp.content if b.type == "text")
            break
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for b in resp.content:
            if b.type != "tool_use" or b.name != "search_cfr":
                continue
            if searches < _MAX_SEARCHES:
                qy = b.input["query"]
                hits = select_context(qy, retrieve(qy, index, method=CHAMPION_METHOD,
                                                   k=CHAMPION_K, embed_model=embed_model,
                                                   bm25=bm25), embed_model)
                start = len(registry)
                registry.extend(hits)
                secs = " · ".join(dict.fromkeys(h.get("section") or h.get("source") for h in hits))
                step(f"🔎 search {searches + 1}: *{qy}* → {secs}")
                content = "\n\n".join(f"[{start + i + 1}] {h['text']}" for i, h in enumerate(hits))
                searches += 1
            else:
                # Budget hit: silently tell the model to stop and answer. No trace line —
                # it can fire once per extra tool call and just clutters the live view.
                content = ("Search budget reached. STOP searching. Write your final answer "
                           "NOW from the passages already returned, citing [n].")
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": content})
        messages.append({"role": "user", "content": results})
    else:
        text = ""  # ran out of turns without a final answer
    fallback_used = False
    if not text.strip() and (fallback_model := _empty_answer_fallback_model()):
        step(f"↻ empty answer; retrying once via **{fallback_model}**…")
        started = time.perf_counter()
        retry = client.messages.create(model=fallback_model, max_tokens=900,
                                       system=AGENTIC_SYSTEM, messages=messages)
        llm_seconds += time.perf_counter() - started
        models.append(retry.model)
        if getattr(retry, "provider", None):
            providers.append(retry.provider)
        finish_reasons.append(getattr(retry, "finish_reason", None) or retry.stop_reason)
        tin += retry.usage.input_tokens
        tout += retry.usage.output_tokens
        text = _response_text(retry)
        fallback_used = True
    meta = {"model": ", ".join(dict.fromkeys(models)) or MODEL,
            "provider": ", ".join(dict.fromkeys(providers)),
            "finish_reason": ", ".join(dict.fromkeys(finish_reasons)),
            "llm_seconds": llm_seconds, "calls": len(models),
            "fallback_used": fallback_used,
            "tokens_in": tin, "tokens_out": tout,
            "cost_usd": _cost_usd(MODEL, tin, tout),
            "method": f"agentic · {searches} searches", "k": CHAMPION_K,
            "searches": searches}
    return text, meta, registry


def _pipeline_dot(found: list[str], n_passages: int, tokens: int) -> str:
    """A tiny Graphviz flow of THIS turn's pipeline (native — no mermaid/CDN dep).

    Question → retrieved sections → kept passages → grounded answer, with the real
    section names and token count so it's specific to the question, not decorative.
    """
    top = " · ".join(found[:3]) or "—"
    return (
        'digraph{rankdir=LR;bgcolor="transparent";pad=0.15;'
        'node[shape=box,style="rounded,filled",fillcolor="#fbf8f1",color="#ded4c1",'
        'fontname="Helvetica",fontsize=10,margin=0.14];edge[color="#2e7d6b",penwidth=1.4];'
        'q[label="① Question"];'
        f'r[label="② Retrieved\\n{top}"];'
        f's[label="③ Kept {n_passages} passages\\n≈{tokens:,} tokens"];'
        'a[label="④ Grounded answer"];q->r->s->a}'
    )


def _source_card(c: dict, query: str | None) -> None:
    """One collapsed source card: our highlighted passage + the authoritative link."""
    with st.expander(f"[{c['n']}] {c['label']}"):
        # Our retrieved passage, with the question's content words highlighted so you
        # see why it matched, plus a separate authoritative link for verification.
        st.markdown(_highlight(c["text"], query))
        url = _ecfr_url(c.get("section"))
        if url:
            st.markdown(f"↗ [Compare with current eCFR — {c['label']}]({url})")


def render_answer(text: str, citations: list[dict], query: str | None) -> None:
    """Render the answer with each source card collapsed right under the paragraph that
    first cites it — evidence sits next to the claim, not grouped at the bottom. Splits
    on blank lines (markdown-safe) and shows each source once (on first citation)."""
    by_n = {c["n"]: c for c in citations}
    shown: set[int] = set()
    for para in _format_answer(text, citations).split("\n\n"):
        if not para.strip():
            continue
        st.markdown(para)
        for n in dict.fromkeys(int(x) for x in re.findall(r"\[(\d+)\]", para)):
            if n in by_n and n not in shown:
                shown.add(n)
                _source_card(by_n[n], query)
    for c in citations:  # safety: any cited source not tied to a paragraph
        if c["n"] not in shown:
            _source_card(c, query)


def render_raw_answer(text: str, meta: dict | None = None) -> None:
    """Expose the provider's user-visible body exactly as received."""
    with st.expander("📄 모델 원문 (사용자에게 반환된 본문)"):
        if text.strip():
            st.code(text, language="markdown")
        else:
            reason = (meta or {}).get("finish_reason") or "종료 사유 미제공"
            st.info(f"모델이 표시 가능한 본문을 반환하지 않았습니다. 종료 사유: {reason}")


def render_footer(meta: dict | None, citations: list[dict], text: str,
                  process: list[str] | None = None, graph: str | None = None,
                  query: str | None = None) -> None:
    """Draw the retrieval process/graph panel, the cost chips, and (only on a refusal)
    the out-of-scope card. Source cards now render INLINE via render_answer, under the
    claim they support, so they are not grouped here anymore.
    """
    if process or graph:
        with st.expander("🔍 How this answer was retrieved", expanded=True):
            if graph:
                st.graphviz_chart(graph, use_container_width=True)
            for s in (process or []):
                st.markdown(s)
    if meta:
        # Uniform teal-soft pills. Headline = total tokens + cost; the in/out split
        # is on hover (title tooltip). Values are our own numbers (no user input),
        # so unsafe_allow_html is safe here.
        total = meta["tokens_in"] + meta["tokens_out"]
        def chip(label, explanation):
            return (f'<span class="chip" title="{escape(explanation, quote=True)}">'
                    f'{escape(str(label))}</span>')
        chips = chip(f'Input {meta["tokens_in"]:,} · Output {meta["tokens_out"]:,} · Total {total:,} tokens',
                     "LLM API가 보고한 입력/출력 토큰 수입니다. 입력에는 질문과 검색 문맥이 포함됩니다.")
        chips += chip(f'~${meta["cost_usd"]:.4f}',
                      "코드의 공급자 가격표를 적용한 참고 추정치입니다. 라우터/무료 모델의 실제 청구액을 보장하지 않습니다.")
        chips += chip(f'{meta["method"]} · K{meta["k"]}',
                      "검색 방식과 검색 단계별 후보 문서 수(K)입니다.")
        chips += chip(meta["model"], "응답에 기록된 실제 모델 ID입니다.")
        if meta.get("provider"):
            chips += chip(meta["provider"], "응답에 기록된 실제 추론 제공자입니다.")
        if meta.get("llm_seconds") is not None:
            chips += chip(f'LLM {meta["llm_seconds"]:.2f}s',
                          "API 요청 왕복 시간의 합입니다. 검색/화면 렌더링 시간은 포함하지 않습니다.")
        if meta.get("finish_reason"):
            chips += chip(f'end: {meta["finish_reason"]}',
                          "제공자가 반환한 종료 사유입니다. length는 토큰 한도에 도달했을 수 있습니다.")
        if meta.get("fallback_used"):
            chips += chip("free fallback used",
                          "첫 응답 본문이 비어 있어 OpenRouter 무료 라우터에 한 번 재요청했습니다. 이 재요청도 무료 호출 한도에 포함됩니다.")
        st.markdown(f'<div class="meta-row">{chips}</div>', unsafe_allow_html=True)
    if not citations and _looks_like_refusal(text):
        # D3: calm out-of-scope card — only on a real refusal, never the loud yellow
        # st.warning. (Source cards render inline under each claim via render_answer.)
        with st.container(border=True):
            st.markdown("⚠︎ Out of scope — I answer only from the indexed 14 CFR material.")


# ── Side-by-side compare: run BOTH retrieval modes on every question ──────────
_LABELS = {"single-shot": "🎯 single-shot", "agentic": "🤖 agentic — fills the gaps"}


def _render_result(res: dict, query: str | None) -> None:
    """Render one column: a factors line + the answer (inline source cards) + panel/footer."""
    m = res.get("meta") or {}
    if m:
        calls = f"{m['searches']} searches" if m.get("searches") is not None else "1 retrieval"
        bits = [f"🔎 **{calls}**"]
        if m.get("passages") is not None:
            bits.append(f"📄 {m['passages']} passages")
        bits.append(f"🔢 {m['tokens_in'] + m['tokens_out']:,} tok")
        bits.append(f"💰 ~${m['cost_usd']:.4f}")
        st.markdown(" · ".join(bits))
    render_answer(res["text"], res.get("citations", []), query)
    render_raw_answer(res["text"], m)
    render_footer(res.get("meta"), res.get("citations", []), res["text"],
                  res.get("process"), graph=res.get("graph"), query=query)


def _render_compare(compare: dict, query: str | None) -> None:
    """Two columns — single-shot on the left, agentic on the right."""
    for col, name in zip(st.columns(2), ("single-shot", "agentic")):
        with col:
            st.markdown(f"#### {_LABELS[name]}")
            _render_result(compare[name], query)


def run_single_shot(q: str, search_query: str, history: list) -> dict:
    """One retrieve → select_context → one generation. Returns a result dict."""
    steps = []
    hits = retrieve(search_query, index, method=CHAMPION_METHOD, k=CHAMPION_K,
                    embed_model=embed_model, bm25=bm25)
    found = list(dict.fromkeys(h.get("section") or h.get("source") for h in hits))
    raw = sum(len(h.get("text", "")) for h in hits)
    steps.append(f"🔎 Embedded on **{embed_model}**; top-{len(hits)}: {' · '.join(found)}")
    hits = select_context(search_query, hits, embed_model)
    sel = sum(len(h.get("text", "")) for h in hits)
    steps.append(f"📉 Trimmed **{raw:,} → {sel:,} chars** · {len(hits)} passages · ≈{sel // 4:,} tokens")
    client = get_client()
    request_messages = history + [{"role": "user",
                                   "content": f"CONTEXT:\n{format_context(hits)}\n\nQUESTION:\n{q}"}]
    started = time.perf_counter()
    resp = client.messages.create(
        model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
        messages=request_messages)
    llm_seconds = time.perf_counter() - started
    text = _response_text(resp)
    models = [resp.model]
    providers = [getattr(resp, "provider", None)] if getattr(resp, "provider", None) else []
    finish_reasons = [getattr(resp, "finish_reason", None) or resp.stop_reason]
    tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    fallback_used = False
    if not text.strip() and (fallback_model := _empty_answer_fallback_model()):
        started = time.perf_counter()
        retry = client.messages.create(model=fallback_model, max_tokens=MAX_TOKENS,
                                       system=SYSTEM_PROMPT, messages=request_messages)
        llm_seconds += time.perf_counter() - started
        text = _response_text(retry)
        models.append(retry.model)
        if getattr(retry, "provider", None):
            providers.append(retry.provider)
        finish_reasons.append(getattr(retry, "finish_reason", None) or retry.stop_reason)
        tin += retry.usage.input_tokens
        tout += retry.usage.output_tokens
        fallback_used = True
    meta = {"model": ", ".join(dict.fromkeys(models)),
            "provider": ", ".join(dict.fromkeys(providers)),
            "finish_reason": ", ".join(dict.fromkeys(finish_reasons)),
            "llm_seconds": llm_seconds, "calls": len(models),
            "fallback_used": fallback_used,
            "tokens_in": tin, "tokens_out": tout,
            "cost_usd": sum(_cost_usd(resp_model, resp.usage.input_tokens, resp.usage.output_tokens)
                             for resp_model, resp in zip(models, [resp] + ([retry] if fallback_used else []))),
            "method": "single-shot", "k": CHAMPION_K, "passages": len(hits)}
    return {"text": text, "meta": meta, "citations": _cited(text, hits),
            "process": steps, "graph": _pipeline_dot(found, len(hits), sel // 4)}


def run_agentic(q: str, draft: str | None = None, on_step=None) -> dict:
    """Model-driven multi-search RAG (search_cfr loop). Returns a result dict.

    `on_step` (optional) is called with each progress line as it happens, so the
    column can show the loop working live instead of just a spinner.

    If `draft` (the single-shot answer) is given, the model is told to keep that exact
    format and use search_cfr to fill ONLY the gaps it marked "Not specified" — so the
    two columns line up and agentic reads as a completion of single-shot, not a redo.

    Fully guarded: any failure degrades to a note in this column so the compare view
    (and the always-working single-shot column) never crashes the page.
    """
    steps = []

    def step(msg):
        steps.append(msg)
        if on_step:
            on_step(msg)  # live-render into the column while the loop runs

    question = q if not draft else (
        f"{q}\n\nA FIRST-PASS answer (from a single retrieval) is below. Cells marked "
        '"Not specified in sources" (or left blank) are GAPS. Use search_cfr to find ONLY '
        "those missing pieces, then reproduce the SAME table and format with the gaps filled "
        "in — keep every row and column already there. Cite [n] from your NEW search results "
        "only (ignore any bracket numbers in the draft).\n\n--- FIRST-PASS DRAFT ---\n" + draft)
    try:
        text, meta, registry = agentic_answer(question, index, embed_model, bm25, step)
        meta["passages"] = len(registry)
        citations = _cited(text, registry)
        found = list(dict.fromkeys(c["section"] for c in citations if c.get("section")))
        return {"text": text or "_(agentic returned no final answer)_", "meta": meta,
                "citations": citations, "process": steps,
                "graph": _pipeline_dot(found or ["—"], len(citations), meta["tokens_in"] // 4)}
    except Exception as e:  # never let agentic break the side-by-side view
        step(f"⚠️ agentic error: {type(e).__name__}: {e}")
        return {"text": f"⚠️ Agentic mode hit an error: `{type(e).__name__}: {e}`",
                "meta": None, "citations": [], "process": steps, "graph": None}


# ── Gap-aware routing: single-shot self-reports its gaps; we fill ONLY those ──
# Cheaper/more deterministic than the full agentic loop: the model NAMES the missing
# sub-topics itself (one call, via report_answer), we retrieve each, then one completion
# generation finishes the answer. Escalates (spends tokens) only when gaps remain.
REPORT_TOOL = {
    "name": "report_answer",
    "description": ("Return your final grounded answer AND list any parts of the question the "
                    "provided context did not let you fully cover."),
    "input_schema": {
        "type": "object",
        "properties": {
            "answer": {"type": "string",
                       "description": "the full grounded answer, with [n] citations"},
            "unmet_parts": {"type": "array", "items": {"type": "string"},
                            "description": ("sub-topics the context did NOT cover, each phrased "
                                            "as a search query (e.g. 'Class D operating rules'). "
                                            "Empty list if the answer is already complete.")},
        },
        "required": ["answer", "unmet_parts"],
    },
}


# Escalation budget. _MAX_GAP_QUERIES bounds the cost of a turn that DOES escalate;
# _GAP_GIVE_UP_AT is the "this question isn't in the corpus" tripwire (see below).
_MAX_GAP_QUERIES = 3
_GAP_GIVE_UP_AT = 5


def select_gap_queries(unmet_parts: list[str]) -> list[str]:
    """The escalation policy: which self-declared gaps are worth an extra retrieval?

    Each query returned costs one retrieve() + more tokens, so this is where we decide
    how much to spend chasing coverage. Returning [] means "single-shot was good enough
    — don't escalate."

    Policy, in order:
      1. Clean: drop blanks and case-insensitive near-duplicates (the model often
         restates the same gap twice in different words).
      2. Bail out if the model declared MANY gaps. A long unmet list almost never
         means "8 cheap lookups away from complete" — it means the question is
         largely OUT OF CORPUS, and each extra retrieval would just pull in
         low-similarity noise the model then has to caveat. Escalating there is
         the worst case: maximum cost, minimum gain.
      3. Cap the rest so a single turn's cost stays bounded and predictable.
    """
    seen, queries = set(), []
    for part in unmet_parts:
        q = " ".join(part.split())  # collapse whitespace; "" for blank entries
        key = q.casefold()
        if not q or key in seen:
            continue
        seen.add(key)
        queries.append(q)
    if len(queries) > _GAP_GIVE_UP_AT:
        return []
    return queries[:_MAX_GAP_QUERIES]


def run_gap_aware(q: str, search_query: str, history: list) -> dict:
    """Single-shot that self-reports gaps (report_answer tool), then fills only those."""
    steps = []
    base = select_context(search_query,
                          retrieve(search_query, index, method=CHAMPION_METHOD, k=CHAMPION_K,
                                   embed_model=embed_model, bm25=bm25), embed_model)
    resp = get_client().messages.create(
        model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
        tools=[REPORT_TOOL], tool_choice={"type": "tool", "name": "report_answer"},
        messages=history + [{"role": "user",
                             "content": f"CONTEXT:\n{format_context(base)}\n\nQUESTION:\n{q}"}])
    tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    tool = next((b for b in resp.content if b.type == "tool_use"), None)
    draft = tool.input.get("answer", "") if tool else ""
    unmet = tool.input.get("unmet_parts", []) if tool else []
    registry = list(base)
    steps.append(f"🎯 single-shot draft · model declared **{len(unmet)}** gap(s)")

    queries = select_gap_queries(unmet)
    if queries:
        for qq in queries:
            more = select_context(qq, retrieve(qq, index, method=CHAMPION_METHOD, k=CHAMPION_K,
                                               embed_model=embed_model, bm25=bm25), embed_model)
            registry += more
            secs = " · ".join(dict.fromkeys(h.get("section") or h.get("source") for h in more))
            steps.append(f"🔎 gap fill: *{qq}* → {secs}")
        resp2 = get_client().messages.create(
            model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content":
                       f"CONTEXT:\n{format_context(registry)}\n\nQUESTION:\n{q}\n\n"
                       "Give the COMPLETE answer in the same format, now filling the gaps."}])
        text = resp2.content[0].text
        tin += resp2.usage.input_tokens
        tout += resp2.usage.output_tokens
    else:
        text = draft
        steps.append("✅ no gaps worth chasing — single-shot was sufficient (no escalation)")

    meta = {"model": MODEL, "tokens_in": tin, "tokens_out": tout,
            "cost_usd": _cost_usd(MODEL, tin, tout),
            "method": f"gap-aware · {len(queries)} fills", "k": CHAMPION_K,
            "searches": len(queries), "passages": len(registry)}
    found = list(dict.fromkeys(h.get("section") or h.get("source") for h in registry))
    return {"text": text, "meta": meta, "citations": _cited(text, registry),
            "process": steps, "graph": _pipeline_dot(found, len(registry), tin // 4)}


st.set_page_config(page_title="FAA RAG Chat", page_icon="🛩️")

# Theme polish (D6): serif headings for the sectional-chart warmth; mono footer chips.
st.markdown(
    """<style>
    /* Widen the centered column a bit — default ~730px felt too narrow on wide
       screens, but full-width would make legal-text lines too long to read. */
    .block-container{max-width:1200px !important}
    h1{font-family:Georgia,"Times New Roman",serif;font-weight:600;letter-spacing:.2px}
    .meta-row{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 2px;
      font-family:ui-monospace,Menlo,"SF Mono",monospace;font-size:12px}
    .meta-row .chip{background:#e4efe9;color:#3f4a45;padding:3px 11px;border-radius:13px}
    /* § citation links → terracotta (verifiable source links inside answers). */
    [data-testid="stChatMessage"] a{color:#b5651d;text-decoration:underline}
    /* Sidebar-jump anchors: offset so the question isn't hidden under the top. */
    .qanchor{position:relative;top:-70px;visibility:hidden}
    </style>""",
    unsafe_allow_html=True,
)

st.title("🛩️ FAA RAG Chat")
st.caption("Answers grounded in cited 14 CFR sources.")
st.info(
    "**자료 기준:** 14 CFR Title 14, 2025년 1월 1일 개정판. "
    "[GovInfo 원문 Vol. 1 (Parts 1–59)]"
    "(https://www.govinfo.gov/content/pkg/CFR-2025-title14-vol1/xhtml/CFR-2025-title14-vol1.html) · "
    "[Vol. 2 (Parts 60–109)]"
    "(https://www.govinfo.gov/content/pkg/CFR-2025-title14-vol2/xhtml/CFR-2025-title14-vol2.html).\n\n"
    "교육용 RAG 데모입니다. 자료가 현재 법규와 다르거나 일부 조항을 포함하지 않을 수 있습니다. "
    "법률 해석·비행 운항 판단에 사용하지 말고, 실제 판단에는 "
    "[최신 eCFR](https://www.ecfr.gov/current/title-14)과 관련 공지를 확인하세요."
)
st.caption("Displayed provider cost is an estimate from this app's rate table, not a bill; verify the active provider's current pricing.")

# Make the public demo's hosting and inference costs explicit in the UI. Keep
# the model wording conditional so a later provider change cannot still claim
# that inference is free. Never display the API key or other secret values here.
_is_openrouter_free = (
    llm.PROVIDER == "openrouter"
    and (llm.MODEL == "openrouter/free" or llm.MODEL.endswith(":free"))
)
with st.container(border=True):
    st.markdown("### 💸 Free demo · shared limits")
    _host_col, _llm_col = st.columns(2)
    with _host_col:
        st.markdown("**App hosting · $0**")
        st.caption(
            "Hosted on [Streamlit Community Cloud](https://docs.streamlit.io/deploy/streamlit-community-cloud). "
            "This workspace currently shows a 2.7 GB per-app resource limit; "
            "apps sleep after 12 hours without traffic."
        )
    with _llm_col:
        if _is_openrouter_free:
            st.markdown("**LLM inference · currently $0**")
            st.caption(
                f"This app uses OpenRouter's free-model route (`{llm.MODEL}`). "
                "The model and provider may change between requests."
            )
        else:
            st.markdown("**LLM inference · check current price**")
            st.caption(
                f"Current route: `{llm.PROVIDER}` / `{llm.MODEL}`. "
                "Provider pricing and quotas may apply."
            )
    if _is_openrouter_free:
        st.caption(
            "OpenRouter's published free-model limit is currently 20 requests/minute "
            "and 50/day by default; accounts that have purchased $10+ in credits can "
            "get up to 1,000/day, still at 20/minute. Failed requests count. "
            "All visitors share this app's key and quota. Each question runs both "
            "answer modes, and agentic search can make several requests, so free "
            "does not mean unlimited or guaranteed availability. "
            "[Check OpenRouter's current limits](https://openrouter.ai/collections/free-models/)."
        )

if "messages" not in st.session_state:
    st.session_state.messages = []

# Sidebar: pick the retrieval embedding model (live A/B), then the question ToC.
with st.sidebar:
    _models = available_models()
    if not _models:
        st.error("No index found. Build one first — `python indexer.py` (champion) or a "
                 "per-model `index.<model>.pkl` — then reload.")
        st.stop()
    _default = "bge" if "bge" in _models else _models[0]
    embed_model = st.selectbox(
        "🔤 Embedding model", _models, index=_models.index(_default), key="embed_pick",
        help="Which prebuilt index to query. Switch to compare retrieval quality "
             "on the same question. Clean deployments build the lighter MiniLM "
             "index when no generated index is present; BGE is the local champion.")
    index, bm25 = get_index_for(embed_model)
    st.caption(f"{len(index):,} chunks · {len(index[0]['embedding'])}-dim · "
               f"{CHAMPION_METHOD} · K{CHAMPION_K}")
    st.caption("Every question runs **both** ways side by side below — "
               "🎯 single-shot vs 🤖 agentic.")
    st.divider()
    st.markdown("### 💬 Questions")
    _qs = [mm["text"] for mm in st.session_state.messages if mm["role"] == "user"]
    if not _qs:
        st.caption("Your questions will appear here.")
    for _n, _qt in enumerate(_qs, 1):
        _short = _qt if len(_qt) <= 45 else _qt[:44] + "…"
        st.markdown(f"[**Q{_n}.** {_short}](#q{_n})")

# Replay the conversation so it survives Streamlit's rerun-on-every-interaction.
qnum = 0
for m in st.session_state.messages:
    if m["role"] == "user":
        qnum += 1
        # Anchor the sidebar links scroll to.
        st.markdown(f"<div id='q{qnum}' class='qanchor'></div>", unsafe_allow_html=True)
    with st.chat_message(m["role"], avatar=AVATARS[m["role"]]):
        if m["role"] != "assistant":
            st.markdown(m["text"])
        elif m.get("compare"):
            _render_compare(m["compare"], m.get("query"))
        else:
            render_answer(m["text"], m.get("citations", []), m.get("query"))
            render_raw_answer(m["text"], m.get("meta"))
            render_footer(m.get("meta"), m.get("citations", []), m["text"],
                          m.get("process"), graph=m.get("graph"), query=m.get("query"))

prompt = st.chat_input("Ask a question about 14 CFR…")
MAX_QUESTION_CHARS = 1200

# Empty-state examples (D5): one click beats typing. Gone once a chat starts.
if not st.session_state.messages:
    st.caption("👋 New here? Try an example below — or ask your own question about 14 CFR.")
    for _q in EXAMPLES:
        if st.button(_q, use_container_width=True):
            prompt = _q

# Record a new question, then rerun so it renders through the replay loop above —
# never live. That removes the live/replay double-render that broke consecutive
# turns. The answer is generated below whenever the last turn is an unanswered user.
if prompt and len(prompt) > MAX_QUESTION_CHARS:
    st.warning(f"Please keep questions under {MAX_QUESTION_CHARS:,} characters.")
    prompt = None

if prompt:
    st.session_state.messages.append({"role": "user", "text": prompt})
    st.rerun()

if st.session_state.messages and st.session_state.messages[-1]["role"] == "user":
    q = st.session_state.messages[-1]["text"]
    # 4c query contextualization (single-shot only): prepend the previous question ONLY
    # for a BARE follow-up so it inherits the topic; a standalone Q searches on its own.
    prev_q = [m["text"] for m in st.session_state.messages[:-1] if m["role"] == "user"]
    search_query = f"{prev_q[-1]} {q}" if prev_q and _is_followup(q) else q
    # Prior turns as plain Q/A for single-shot generation (use the agentic answer as the
    # assistant side of past compare turns; agentic mode manages its own history).
    history = []
    for m in st.session_state.messages[:-1]:
        if m["role"] == "user":
            history.append({"role": "user", "content": m["text"]})
        elif m.get("compare"):
            history.append({"role": "assistant", "content": m["compare"]["agentic"]["text"]})
        elif m.get("text"):
            history.append({"role": "assistant", "content": m["text"]})

    with st.chat_message("assistant", avatar=AVATARS["assistant"]):
        col_ss, col_ag = st.columns(2)
        with col_ss:
            st.markdown("#### 🎯 single-shot")
            with st.spinner("Retrieving + answering…"):
                res_ss = run_single_shot(q, search_query, history)
            _render_result(res_ss, search_query)
        with col_ag:
            st.markdown("#### 🤖 agentic — fills the gaps")
            with st.status("Running the agentic search loop…", expanded=True) as status:
                st.caption("It repeats **call `search_cfr` → read hits → search again** until it "
                           "has every part (budget 3), then writes the answer:")
                st.code(AGENTIC_LOOP_SRC, language="python")
                st.markdown("**Live trace**")
                _live = st.empty()
                _seen: list[str] = []

                def _on_step(msg: str) -> None:
                    _seen.append(msg)
                    _live.markdown("\n\n".join(f"`▶` {s}" for s in _seen))

                res_ag = run_agentic(q, res_ss["text"], on_step=_on_step)
                _n = (res_ag.get("meta") or {}).get("searches", "?")
                status.update(label=f"Agentic loop done — {_n} searches",
                              state="complete", expanded=False)
            _render_result(res_ag, search_query)

    st.session_state.messages.append(
        {"role": "assistant", "compare": {"single-shot": res_ss, "agentic": res_ag},
         "query": search_query})
