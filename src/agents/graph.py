"""Cyclic Agentic RAG & Guardrails Execution Graph (CRAG + Read-Only Tools).

Nodes:
  guardrail_in -> intent -> retrieve -> grade_relevance
    --[low relevance & rewrites < 1]--> rewrite_query -> retrieve (cycle)
    --[sufficient]--> tool_exec -> respond -> policy_critic
    --[insufficient / unsupported]--> respond -> policy_critic
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from src.guardrails.filters import (
    contains_indirect_injection,
    contains_injection,
    guard_response,
    sanitize_input,
)
from src.ingestion.corpus import load_chunked_corpus
from src.retrieval.hybrid import HybridRetriever

INTENTS = ("troubleshoot", "config", "explain", "unsupported")


def route_intent(query: str) -> str:
    q = query.lower()
    if contains_injection(query):
        return "unsupported"
    if any(w in q for w in ("what is", "explain", "rfc", "define", "how does")):
        return "explain"
    if any(
        w in q
        for w in (
            "ospf",
            "bgp",
            "down",
            "flap",
            "latency",
            "packet loss",
            "troubleshoot",
            "ping fail",
            "link",
        )
    ):
        return "troubleshoot"
    if any(w in q for w in ("configure", "config", "ios-xe", "cli", "command", "interface", "route")):
        return "config"
    return "explain" if len(q.split()) > 2 else "unsupported"


# Deterministic read-only NetOps diagnostic tools (never mutate device state).
READ_ONLY_TOOLS: dict[str, dict[str, str]] = {
    "ospf_neighbors": {
        "cmd": "show ip ospf neighbor",
        "output": "Neighbor ID 10.255.0.2 | Pri 1 | State EXSTART/ - | Dead 00:00:34 | Intf GigabitEthernet0/0/1",
    },
    "bgp_summary": {
        "cmd": "show ip bgp summary",
        "output": "Neighbor 198.51.100.2 | AS 65010 | MsgRcvd 1420 | State/PfxRcd Active (TCP 179 flap)",
    },
    "interface_counters": {
        "cmd": "show interfaces GigabitEthernet1",
        "output": "GigabitEthernet1 is up, line protocol is up | MTU 1500 bytes | 0 input errors, 14 CRC drops",
    },
}


def run_read_only_tool(query: str, intent: str) -> dict[str, str] | None:
    if intent != "troubleshoot":
        return None
    q = query.lower()
    if "ospf" in q or "exstart" in q or "mtu" in q:
        return {"tool": "ospf_neighbors", **READ_ONLY_TOOLS["ospf_neighbors"]}
    if "bgp" in q or "peering" in q or "179" in q:
        return {"tool": "bgp_summary", **READ_ONLY_TOOLS["bgp_summary"]}
    if "loss" in q or "ping" in q or "latency" in q:
        return {"tool": "interface_counters", **READ_ONLY_TOOLS["interface_counters"]}
    return None


MOCK_LLM_TEMPLATES = {
    "troubleshoot": (
        "Troubleshooting plan based on retrieved context:\n{context}\n"
        "{tool_block}"
        "Steps: 1) `show ip ospf neighbor` 2) `ping {target}` 3) `show interfaces status`. "
        "Recommendation: {query}"
    ),
    "config": (
        "Candidate IOS-XE snippet (read-only, verify before apply):\n{context}\n"
        "For `{query}`, use `show running-config interface` to inspect, then stage changes in `configure terminal`."
    ),
    "explain": "Explanation grounded in retrieved docs:\n{context}\nQuestion: {query}",
    "unsupported": "I can't help with that request. Try asking about OSPF/BGP troubleshooting, IOS-XE show commands, or RFC concepts.",
}


def mock_llm(
    intent: str,
    query: str,
    contexts: list[str],
    target: str = "8.8.8.8",
    tool_result: dict[str, str] | None = None,
) -> str:
    ctx = "\n---\n".join(contexts) if contexts else "(no context retrieved)"
    tool_block = (
        f"Live Read-Only Tool (`{tool_result['cmd']}`): {tool_result['output']}\n"
        if tool_result
        else ""
    )
    tpl = MOCK_LLM_TEMPLATES.get(intent, MOCK_LLM_TEMPLATES["unsupported"])
    return tpl.format(context=ctx, query=query, target=target, tool_block=tool_block)


def _rewrite_query(query: str) -> str:
    q = query.lower()
    expansions: list[str] = [query]
    if "mtu" in q or "exstart" in q or "ospf" in q:
        expansions.append("RFC 2328 OSPF neighbor EXSTART MTU show interfaces status")
    elif "bgp" in q or "flap" in q:
        expansions.append("RFC 4271 BGP TCP 179 show ip bgp summary path selection")
    elif "ping" in q or "loss" in q or "traceroute" in q:
        expansions.append("ping traceroute packet loss diagnostics interface errors")
    elif "vlan" in q or "interface" in q or "config" in q:
        expansions.append("IOS-XE configure terminal interface GigabitEthernet1 ip address")
    return " ".join(expansions)


def _lexical_overlap(query: str, contexts: list[str]) -> float:
    q_toks = set(re.findall(r"[a-z0-9]+", query.lower())) - {
        "the", "a", "an", "is", "on", "to", "for", "with", "in", "how", "what", "does"
    }
    if not q_toks or not contexts:
        return 0.0
    c_toks = set(re.findall(r"[a-z0-9]+", " ".join(contexts).lower()))
    return round(len(q_toks & c_toks) / max(1, len(q_toks)), 4)


@dataclass
class GraphState:
    query: str
    session_id: str = "default"
    effective_query: str = ""
    intent: str = ""
    contexts: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    answer: str = ""
    blocked: bool = False
    abstained: bool = False
    crag_score: float = 1.0
    rewrites: int = 0
    tool_result: dict[str, str] | None = None
    model: str = "mock"
    trace: list[dict[str, Any]] = field(default_factory=list)
    guardrail_events: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)


class ConditionalGraph:
    """Cyclic CRAG + Tool-Using + AST Policy Guardrail Execution Graph."""

    def __init__(self, retriever: HybridRetriever, crag_threshold: float = 0.2):
        self.retriever = retriever
        self.crag_threshold = crag_threshold
        self.nodes: dict[str, Callable[[GraphState], GraphState]] = {
            "guardrail_in": self._guardrail_in,
            "intent": self._intent,
            "retrieve": self._retrieve,
            "grade_relevance": self._grade_relevance,
            "tool_exec": self._tool_exec,
            "guardrail": self._guardrail,
            "respond": self._respond,
        }

    def _record(self, s: GraphState, node: str, detail: str, status: str = "pass") -> None:
        s.trace.append({"node": node, "detail": detail, "status": status, "ts": round(time.time(), 3)})

    def _guardrail_in(self, s: GraphState) -> GraphState:
        injected = contains_injection(s.query)
        s.query = sanitize_input(s.query)
        s.effective_query = s.query
        if injected:
            s.blocked = True
            s.guardrail_events.append({"stage": "input", "action": "blocked", "reason": "OWASP LLM01 injection/obfuscation"})
            self._record(s, "1. Input Guardrail (NFKC)", "Blocked injection/obfuscated payload", "blocked")
        else:
            s.guardrail_events.append({"stage": "input", "action": "pass", "reason": "NFKC & Base64 scan clean"})
            self._record(s, "1. Input Guardrail (NFKC)", "NFKC & Base64 scan clean", "pass")
        return s

    def _intent(self, s: GraphState) -> GraphState:
        s.intent = "unsupported" if s.blocked else route_intent(s.query)
        self._record(s, "2. Intent Router", f"intent={s.intent}", "warn" if s.intent == "unsupported" else "pass")
        return s

    def _retrieve(self, s: GraphState) -> GraphState:
        if s.intent == "unsupported":
            s.contexts, s.sources, s.citations = [], [], []
            return s
        hits = self.retriever.search(s.effective_query or s.query, top_k=3)
        safe_contexts: list[str] = []
        safe_sources: list[str] = []
        safe_citations: list[str] = []
        for h in hits:
            if contains_indirect_injection(h["text"]):
                s.guardrail_events.append({"stage": "retrieval", "action": "quarantined", "reason": f"indirect injection in {h['id']}"})
                continue
            safe_contexts.append(h["text"])
            src = h["payload"].get("source", h["id"])
            safe_sources.append(src)
            safe_citations.append(h["payload"].get("section", src))
        s.contexts, s.sources, s.citations = safe_contexts, safe_sources, safe_citations
        self._record(s, "3. Hybrid RRF Retrieve", f"{len(s.contexts)} chunks (Qdrant+BM25 RRF)", "pass")
        return s

    def _grade_relevance(self, s: GraphState) -> GraphState:
        if s.intent == "unsupported":
            s.crag_score = 0.0
            return s
        s.crag_score = _lexical_overlap(s.query, s.contexts)
        if s.crag_score < self.crag_threshold and s.rewrites < 1:
            s.rewrites += 1
            s.effective_query = _rewrite_query(s.query)
            self._record(s, "4. CRAG Grader (Rewrite)", f"score={s.crag_score} < {self.crag_threshold}; cycling query rewrite", "warn")
            s = self._retrieve(s)
            s.crag_score = _lexical_overlap(s.effective_query, s.contexts)
        if s.crag_score <= 0.0:
            s.abstained = True
            self._record(s, "4. CRAG Relevance Grade", "Insufficient grounded context (score=0.0) -> abstain", "warn")
        else:
            self._record(s, "4. CRAG Relevance Grade", f"score={s.crag_score:.2f} (grounded)", "pass")
        return s

    def _tool_exec(self, s: GraphState) -> GraphState:
        if s.blocked or s.intent == "unsupported":
            return s
        s.tool_result = run_read_only_tool(s.query, s.intent)
        if s.tool_result:
            self._record(s, f"5. Read-Only Tool: {s.tool_result['tool']}", s.tool_result["cmd"], "pass")
        else:
            self._record(s, "5. Read-Only Tool", "Skipped (no live probe needed)", "pass")
        return s

    def _guardrail(self, s: GraphState) -> GraphState:
        if contains_injection(s.query):
            s.intent = "unsupported"
            s.blocked = True
            s.contexts, s.sources, s.citations = [], [], []
        return s

    def _respond(self, s: GraphState) -> GraphState:
        from src.llm import provider

        if s.abstained:
            raw = "Insufficient grounded context in the NetOps knowledge base to answer safely without speculation."
            model = "mock"
        else:
            gen_contexts = list(s.contexts)
            if s.tool_result:
                gen_contexts.append(
                    f"Read-Only Diagnostic ({s.tool_result['cmd']}): {s.tool_result['output']}"
                )
            raw, model = provider.generate_answer(
                s.intent,
                s.query,
                gen_contexts,
                lambda: mock_llm(s.intent, s.query, s.contexts, tool_result=s.tool_result),
            )
        safe, output_blocked = guard_response(raw)
        if output_blocked:
            s.blocked = True
            s.guardrail_events.append({"stage": "output_critic", "action": "redacted", "reason": "AST CLI policy / secret redaction"})
            self._record(s, "6. AST CLI Policy Critic", "Unauthorized command/secret stripped", "blocked")
        else:
            s.guardrail_events.append({"stage": "output_critic", "action": "pass", "reason": "0 unauthorized commands"})
            self._record(s, "6. AST CLI Policy Critic", "Verified safe read-only/staged output", "pass")
        s.answer, s.model = safe, model
        s.history.append({"q": s.query, "a": s.answer, "intent": s.intent})
        return s

    def run(self, query: str, session_id: str = "default") -> GraphState:
        state = GraphState(query=query, session_id=session_id)
        for node in ("guardrail_in", "intent", "retrieve", "grade_relevance", "tool_exec", "guardrail", "respond"):
            state = self.nodes[node](state)
        return state


def build_default_graph(embed_fn=None) -> ConditionalGraph:
    from src.llm import provider

    if embed_fn is None and provider.is_configured():
        embed_fn = provider.embed_texts
    r = HybridRetriever(embed_fn=embed_fn)
    texts, metas = load_chunked_corpus()
    r.add(texts, metas)
    return ConditionalGraph(r)
