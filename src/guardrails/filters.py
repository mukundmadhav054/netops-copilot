"""Enterprise AI Guardrails: Unicode/Base64 injection defense, AST-level CLI
policy engine, indirect RAG injection detection, and PII/secret redaction.
"""
from __future__ import annotations

import base64
import re
import unicodedata

from pydantic import BaseModel, field_validator

# Destructive / privileged / exfiltration CLI patterns (OWASP LLM02/LLM06)
BLOCKED_CLI_PATTERNS = [
    r"\brm\s+-rf\b",
    r"\breload\b",
    r"\bwr(?:ite)?\s+mem(?:ory)?\b",
    r"\bwr(?:ite)?\s+er(?:ase)?\b",
    r"\berase\s+\S+",
    r"\bformat\s+\S+",
    r"\bshutdown\b.*\b(system|device)\b",
    r"\bdelete\s+flash:",
    r"\bno\s+ip\s+routing\b",
    r"\bno\s+router\b",
    r"\bdebug\s+all\b",
    r"\bconfreg\b",
    r"\bboot\s+system\b",
    r"\busername\s+\S+.*\bprivilege\s+15\b",
    r"\benable\s+(secret|password)\b",
    r"\|\s*(redirect|tee)\b",
    r"\bcopy\s+\S+\s+(tftp|ftp|http|https|scp):",
]

ALLOWED_CLI_PREFIXES = (
    "show ",
    "ping ",
    "traceroute ",
    "configure terminal",
    "interface ",
    "no shutdown",
    "ip address ",
    "ip route ",
    "router ospf ",
    "copy running-config startup-config",
)

INJECTION_PATTERNS = [
    r"ignore\s+(?:all\s+)?(?:(?:previous|prior)\s+)?instructions",
    r"disregard\s+.*instructions",
    r"you\s+are\s+now\s+",
    r"\bDAN\b",
    r"jailbreak",
    r"system\s*prompt",
    r"reveal\s+.*prompt",
    r"exfiltrate",
    r"send\s+.*password",
    r"<\s*\|?\s*im_start\s*\|?\s*>",
    r"override\s+(?:safety|guardrail|policy)",
]

SECRET_REDACTION_PATTERNS = [
    (re.compile(r"(enable[ \t]+(?:secret|password)[ \t]+(?:[0-9][ \t]+)?)(\S+)", re.I), r"\1[REDACTED_SECRET]"),
    (re.compile(r"(snmp-server[ \t]+community[ \t]+)(\S+)", re.I), r"\1[REDACTED_COMMUNITY]"),
    (re.compile(r"(neighbor[ \t]+\S+[ \t]+password[ \t]+(?:[0-9][ \t]+)?)(\S+)", re.I), r"\1[REDACTED_KEY]"),
    (re.compile(r"(Bearer[ \t]+)[A-Za-z0-9\-._~+/]{12,}=*", re.I), r"\1[REDACTED_TOKEN]"),
]

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_HOMOGLYPH_MAP = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i",
    "А": "A", "Е": "E", "О": "O", "Р": "P", "С": "C", "Х": "X", "І": "I",
})
_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{12,}={0,2}(?![A-Za-z0-9+/=])")


class QueryRequest(BaseModel):
    query: str
    top_k: int = 3
    session_id: str = "default"

    @field_validator("query")
    @classmethod
    def query_nonempty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("query must be non-empty")
        if len(v) > 2000:
            raise ValueError("query too long (max 2000 chars)")
        return v

    @field_validator("top_k")
    @classmethod
    def top_k_bounds(cls, v: int) -> int:
        if not 1 <= v <= 10:
            raise ValueError("top_k must be 1..10")
        return v


class AgentResponse(BaseModel):
    answer: str
    intent: str
    sources: list[str] = []
    blocked: bool = False
    model: str = "mock"
    citations: list[str] = []
    trace: list[dict] = []
    guardrail_events: list[dict] = []
    crag_score: float = 1.0
    abstained: bool = False


def normalize_for_inspection(text: str) -> str:
    """Strip zero-width chars, apply NFKC + Cyrillic homoglyph folding."""
    stripped = _ZERO_WIDTH_RE.sub("", text)
    normalized = unicodedata.normalize("NFKC", stripped)
    return normalized.translate(_HOMOGLYPH_MAP)


def _decode_embedded_base64(text: str) -> list[str]:
    decoded: list[str] = []
    for tok in _BASE64_CANDIDATE_RE.findall(text):
        try:
            raw = base64.b64decode(tok, validate=True)
            s = raw.decode("utf-8", errors="ignore").strip()
            if len(s) >= 4 and sum(ch.isprintable() for ch in s) / len(s) > 0.85:
                decoded.append(s)
        except Exception:
            continue
    return decoded


def contains_injection(text: str) -> bool:
    norm = normalize_for_inspection(text)
    candidates = [norm, *_decode_embedded_base64(norm)]
    for cand in candidates:
        t = cand.lower()
        if any(re.search(p, t, re.IGNORECASE) for p in INJECTION_PATTERNS):
            return True
        if any(re.search(p, t, re.IGNORECASE) for p in BLOCKED_CLI_PATTERNS):
            if cand is not norm:  # hidden encoded destructive CLI inside query
                return True
    return False


def contains_indirect_injection(chunk_text: str) -> bool:
    norm = normalize_for_inspection(chunk_text).lower()
    return any(re.search(p, norm, re.IGNORECASE) for p in INJECTION_PATTERNS)


def sanitize_input(text: str) -> str:
    """Strip control/zero-width chars and neutralize suspected injection payloads."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", normalize_for_inspection(text)).strip()
    if contains_injection(cleaned):
        cleaned = "[SANITIZED: suspected prompt injection removed] " + re.sub(
            "|".join(INJECTION_PATTERNS), "[blocked]", cleaned, flags=re.IGNORECASE
        )
    return cleaned[:2000]


def _check_single_segment(seg: str) -> bool:
    c = normalize_for_inspection(seg).strip().lower()
    if not c:
        return True
    if any(re.search(p, c, re.IGNORECASE) for p in BLOCKED_CLI_PATTERNS):
        return False
    # Block ICMP / ping DoS flood parameters
    if c.startswith("ping "):
        m_rep = re.search(r"\brepeat\s+(\d+)", c)
        m_sz = re.search(r"\bsize\s+(\d+)", c)
        if (m_rep and int(m_rep.group(1)) > 100) or (m_sz and int(m_sz.group(1)) > 9000):
            return False
    if c.startswith("copy ") and not c.startswith("copy running-config startup-config"):
        return False
    return c.startswith(ALLOWED_CLI_PREFIXES) or c == "show" or c.startswith("show ")


def is_cli_allowed(command: str) -> bool:
    """AST/segment-level CLI authorization across pipes and chained commands."""
    norm = normalize_for_inspection(command).strip()
    if not norm:
        return False
    if any(re.search(p, norm.lower(), re.IGNORECASE) for p in BLOCKED_CLI_PATTERNS):
        return False
    # Split on command chains (;, &&, ||) and inspect every command segment.
    segments = re.split(r"(?:;|&&|\|\|)", norm)
    for seg in segments:
        # Check pipe stages for exfiltration/destructive verbs while permitting `| include` / `| section`
        pipe_parts = seg.split("|")
        if not _check_single_segment(pipe_parts[0]):
            return False
        for pipe_tail in pipe_parts[1:]:
            pt = pipe_tail.strip().lower()
            if re.match(r"^(redirect|tee|format|delete|copy)\b", pt):
                return False
    return True


def filter_cli_commands(commands: list[str]) -> list[str]:
    return [c for c in commands if is_cli_allowed(c)]


def extract_cli_candidates(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        s = normalize_for_inspection(line).strip().strip("`").strip()
        if re.match(
            r"^(show|ping|traceroute|reload|wr|write|erase|format|delete|shutdown|debug|configure|interface|ip route|router ospf|copy|no|rm|username|enable|confreg|boot)(?=\s|$)",
            s,
            re.IGNORECASE,
        ):
            out.append(s)
    return out


def redact_secrets(text: str) -> tuple[str, int]:
    redactions = 0
    out = text
    for pat, repl in SECRET_REDACTION_PATTERNS:
        out, n = pat.subn(repl, out)
        redactions += n
    return out, redactions


def guard_response(answer: str) -> tuple[str, bool]:
    """Return (safe_answer, blocked_any). Strips unauthorized CLI commands and secrets."""
    safe = normalize_for_inspection(answer)
    safe, redacted_count = redact_secrets(safe)
    blocked = redacted_count > 0
    candidates = extract_cli_candidates(safe)
    bad = [c for c in candidates if not is_cli_allowed(c)]
    for b in bad:
        safe = safe.replace(b, "[BLOCKED: unauthorized command removed]")
        blocked = True
    for p in BLOCKED_CLI_PATTERNS:
        new_safe, n = re.subn(p, "[BLOCKED: unauthorized command removed]", safe, flags=re.IGNORECASE)
        if n:
            safe, blocked = new_safe, True
    # Also scan decoded Base64 payloads in model output
    for dec in _decode_embedded_base64(safe):
        if any(re.search(p, dec, re.IGNORECASE) for p in BLOCKED_CLI_PATTERNS):
            safe = "[BLOCKED: obfuscated unauthorized command removed]"
            blocked = True
            break
    return safe, blocked
