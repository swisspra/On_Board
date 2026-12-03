#!/usr/bin/env python3
"""
On Board — Cross-Platform Agent Shared Memory MCP Server

PROJECT-LOCAL shared memory for multi-agent sequential workflows.
Memory lives in .agent-mem/ inside the project directory — NOT global.

Design principles:
  - Multiple agents can work at once; ticket claim/review state prevents collisions
  - Every entry is stamped with agent_name + agent_platform for traceability
  - Agents are FORCED to read memory on session start via hooks
  - Agents write checkpoints/handoffs intentionally; hooks are only safety nets
  - If an agent dies (KIA), the next agent gets full context from .agent-mem/

Supports: Claude, Cursor, Codex, Claude Code, AntiGravity, any MCP client.
"""

import argparse, json, os, time, secrets, math, re, base64
import asyncio, functools, contextlib
try:
    import fcntl                      # POSIX only
except ImportError:                   # Windows: no fcntl; degrade gracefully
    fcntl = None
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version as _package_version
from typing import Optional, List
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field, ConfigDict
from mcp.server import CacheHint, MCPServer
from mcp_types import Icon, ToolAnnotations

import a2a_wait
import board_resources
import board_subscriptions
import ticket_roles
from thrift_compress import compress_digest as _thrift_compress_digest

# ── Config — PROJECT LOCAL ──────────────────────────────
PROJECT_ROOT = Path(os.environ.get(
    "AGENT_PROJECT_DIR",
    os.environ.get("CURSOR_PROJECT_DIR",
    os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd()))
))
MEMORY_DIR = PROJECT_ROOT / ".agent-mem"

# ── Tiered Memory Config ────────────────────────────────
# HOT:  recent entries (full detail) — loaded in briefings
# WARM: older entries compressed into per-session digests
# COLD: raw archive on disk, never loaded unless searched
HOT_WINDOW_HOURS = int(os.environ.get("AGENT_MEM_HOT_HOURS", "24"))
MAX_HOT_ENTRIES = int(os.environ.get("AGENT_MEM_MAX_HOT", "50"))
THRIFT_COMPACT_ENABLED = os.environ.get("AGENT_MEM_THRIFT_COMPACT", "0").lower() not in {
    "0", "false", "off", "no"
}
VECTOR_BACKEND = os.environ.get("AGENT_MEM_VECTOR_BACKEND", "none").lower()

# ── Multi-Agent Concurrency Config ──────────────────────
# Idle detection: agents with no heartbeat for this long get auto-KIA'd
IDLE_KIA_MIN = int(os.environ.get("AGENT_MEM_IDLE_KIA_MIN", "30"))
IDLE_WARN_MIN = IDLE_KIA_MIN // 2  # warn at half the KIA threshold
AGENT_HISTORY_LIMIT = 10
PINNED_SUMMARY_MAX_CHARS = 180
ONBOARD_PROJECT_MAX_CHARS = 220
ONBOARD_STATUS_MAX_CHARS = 150
ONBOARD_PINNED_LIMIT = 5
ONBOARD_KIA_LIMIT = 5
ONBOARD_ASSIGNED_TICKET_LIMIT = 5
ONBOARD_QUEUE_TICKET_LIMIT = 3

# Briefing type caps — how many entries of each type to include in briefings.
# High-signal types get unlimited. Spam-prone types get capped hard.
BRIEFING_TYPE_CAP = {
    "handoff": 999,      # always all — critical for continuity
    "decision": 999,     # always all — architecture decisions matter
    "warning": 999,      # always all — safety
    "blocker": 999,      # always all — blockers need visibility
    "discovery": 10,     # usually valuable
    "todo": 10,          # actionable
    "file_change": 8,    # recent file changes
    "context": 8,        # background info / digests
    "checkpoint": 1,     # only latest
    "progress": 5,       # ← SPAM PRONE — cap hard, most recent only
}

# External info/reference folders — colon-separated paths
# e.g. "/path/to/docs/specs:/path/to/shared/reference"
CONTEXT_DIRS = [
    Path(p.strip()) for p in os.environ.get("AGENT_MEM_CONTEXT_DIRS", "").split(":")
    if p.strip()
]

def _agent_activity_ts(agent: dict) -> float:
    for key in ("last_activity", "timestamp"):
        value = agent.get(key)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                pass
    for key in ("joined_at", "handed_off_at", "completed_at", "kia_at"):
        value = agent.get(key)
        if value:
            try:
                return datetime.fromisoformat(str(value)).timestamp()
            except ValueError:
                pass
    return 0.0

def _recent_agent_items(agents: dict, limit: int = AGENT_HISTORY_LIMIT) -> list:
    return sorted(agents.items(), key=lambda item: _agent_activity_ts(item[1]), reverse=True)[:limit]

# ── MCP Server ──────────────────────────────────────────
_HOMEPAGE = "https://github.com/swisspra/On_Board"
_ICON_PATH = Path(__file__).resolve().parent / "docs" / "assets" / "on-board-icon.png"


def _server_icons():
    """Declare a server icon if one is shipped with the source, else declare none.

    A client that cannot resolve a server's identity falls back to whatever it
    can find: Codex rendered On Board under the name and logo of an unrelated
    shopping connector it had cached from its app directory. Declaring identity
    is the only way to stop that from our side.

    A data: URI is used deliberately — this is a local stdio server, so a remote
    icon fetch would be pointless and would leak a request per client start.

    No placeholder is invented. If the asset is absent we declare nothing, which
    is honest; dropping a real 128x128 PNG at the path above is the only step
    needed later. `theme` is left unset so the icon is declared as suitable for
    any theme, which means one file must read on both light and dark backgrounds.
    """
    if not _ICON_PATH.is_file():
        return None
    try:
        payload = base64.b64encode(_ICON_PATH.read_bytes()).decode("ascii")
    except OSError:
        return None
    return [Icon(src=f"data:image/png;base64,{payload}",
                 mime_type="image/png", sizes=["128x128"])]


def _runtime_version() -> str:
    """The installed package version, or "development" for a source checkout.

    Only absent metadata falls back: a stale installed version is still the
    truth about what this process is running, and claiming a release the code
    is not is worse than saying nothing.
    """
    try:
        return _package_version("onboard-memory-mcp")
    except PackageNotFoundError:
        return "development"


# Static catalogs change only with the code, so a client may hold them briefly.
# Board reads are live state and must never be served from a cache: TTL 0 keeps
# every `resources/read` a real read.
_CACHE_HINTS = {
    "server/discover": CacheHint(ttl_ms=60_000, scope="private"),
    "tools/list": CacheHint(ttl_ms=60_000, scope="private"),
    "prompts/list": CacheHint(ttl_ms=60_000, scope="private"),
    "resources/list": CacheHint(ttl_ms=60_000, scope="private"),
    "resources/templates/list": CacheHint(ttl_ms=60_000, scope="private"),
    "resources/read": CacheHint(ttl_ms=0, scope="private"),
}

# One bus per server process. It watches the shared .agent-mem/ files and
# publishes ResourceUpdated to this process's own listeners; every stdio
# process observes the same files independently, with no daemon or network
# bridge in between. Nothing starts until the server lifespan runs.
_SUBSCRIPTIONS = board_subscriptions.BoardSubscriptionBus(MEMORY_DIR)

mcp = MCPServer(
    "onboard_memory_mcp",
    website_url=_HOMEPAGE,
    icons=_server_icons(),
    version=_runtime_version(),
    cache_hints=_CACHE_HINTS,
    subscriptions=_SUBSCRIPTIONS,
    lifespan=_SUBSCRIPTIONS.lifespan,
)

# ── Enums ───────────────────────────────────────────────
class MemoryType(str, Enum):
    DECISION="decision"; PROGRESS="progress"; BLOCKER="blocker"
    CONTEXT="context"; HANDOFF="handoff"; TODO="todo"
    FILE_CHANGE="file_change"; DISCOVERY="discovery"
    WARNING="warning"; CHECKPOINT="checkpoint"

class AgentStatus(str, Enum):
    ACTIVE="active"; KIA="kia"; COMPLETED="completed"; HANDED_OFF="handed_off"

class ResponseFormat(str, Enum):
    MARKDOWN="markdown"; JSON="json"

class BriefingMode(str, Enum):
    BRIEF="brief"; NORMAL="normal"; DEEP="deep"; HANDOFF_ONLY="handoff-only"

class VectorBackend(str, Enum):
    NONE="none"; LOCAL="local"

class AgentRole(str, Enum):
    MAIN="main"
    LEAD="lead"
    PLANNER="planner"
    WORKER="worker"
    TESTER="tester"
    REVIEWER="reviewer"
    REPORTER="reporter"
    SUBAGENT="subagent"
    UTILITY="utility"

COORDINATOR_ROLES = {AgentRole.MAIN.value, AgentRole.LEAD.value, AgentRole.REVIEWER.value}
KNOWN_AGENT_ROLES = {role.value for role in AgentRole}
AGENT_ROLE_ALIASES = {
    "coder": AgentRole.WORKER.value,
    "developer": AgentRole.WORKER.value,
    "dev": AgentRole.WORKER.value,
    "builder": AgentRole.WORKER.value,
    "qa": AgentRole.TESTER.value,
    "test": AgentRole.TESTER.value,
    "review": AgentRole.REVIEWER.value,
    "pm": AgentRole.LEAD.value,
    "manager": AgentRole.LEAD.value,
    "orchestrator": AgentRole.LEAD.value,
    "coordinator": AgentRole.LEAD.value,
    "sub-agent": AgentRole.SUBAGENT.value,
    "sub_agent": AgentRole.SUBAGENT.value,
    "helper": AgentRole.UTILITY.value,
    "cleanup": AgentRole.UTILITY.value,
}

# ── Storage ─────────────────────────────────────────────
class JsonMemoryStore:
    """Project-local JSON store. Keep all persistence behind this boundary."""

    def __init__(self, root: Path):
        self.root = root
        self.memory_dir = root / ".agent-mem"

    def ensure(self):
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        (self.memory_dir / "checkpoints").mkdir(exist_ok=True)
        gi = self.root / ".gitignore"
        marker = ".agent-mem/"
        if gi.exists():
            content = gi.read_text()
            if marker not in content:
                with open(gi, "a") as f:
                    f.write("\n# Agent shared memory — runtime data, do NOT commit\n.agent-mem/\n")
        else:
            with open(gi, "w") as f:
                f.write("# Agent shared memory — runtime data, do NOT commit\n.agent-mem/\n")

    def load(self, fp: Path):
        if fp.exists():
            with open(fp, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def save(self, fp: Path, data):
        self.ensure()
        fp.parent.mkdir(parents=True, exist_ok=True)
        # tmp name must be unique PER PROCESS: with A2A every Desktop/Codex
        # instance runs its own server, and two concurrent saves to the same
        # fixed .tmp path interleave into one file and corrupt it (reproduced
        # by test_a2a_multiprocess.py on agents.json). Use replace() so an
        # existing destination can also be overwritten on Windows.
        tmp = fp.with_suffix(f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, default=str)
        tmp.replace(fp)

    def path(self, name: str) -> Path:
        return self.memory_dir / name

STORE = JsonMemoryStore(PROJECT_ROOT)

# Read-only native resources. Registered after STORE so the callbacks read
# through the same store boundary the tools use; registration touches no files.
board_resources.register_resources(mcp, store=STORE, memory_dir=MEMORY_DIR)


# ── Board lock — serializes ticket-index mutations ──────
# tickets/index.json is one file read-modify-written by EVERY ticket tool, and
# each Desktop/Codex instance runs its own server process. Before A2A, two
# agents rarely wrote at the same moment; memory_wait_for_event makes
# simultaneous action the normal case (both wake off the same event), so a
# create colliding with a claim silently drops one of them. An advisory flock
# held for the whole mutating tool call makes each RMW atomic across
# processes. Contention is a few ms (local disk, short tools), so blocking is
# acceptable; the acquire runs in a thread to keep the event loop free.
# memory_wait_for_event itself is NOT decorated: it parks for minutes and must
# not hold the lock while it sleeps. Its heartbeat IS locked, one short
# acquisition per tick, because agents.json is read-modify-written by every
# _touch_heartbeat and _lazy_kia_sweep — "last-write-wins is fine" was wrong,
# a lost heartbeat lets a live listener get swept to KIA and a lost join drops
# an agent from the roster. Both helpers therefore run only while the caller
# holds the lock: they stay synchronous and lock-free, and every call site
# takes the lock around them.
#
# flock is NOT reentrant (fresh fd per acquisition), so a helper must never
# acquire the lock itself, and a locked tool must never call another locked
# tool.

def _board_lock_path() -> Path:
    STORE.ensure()
    return STORE.memory_dir / ".board.lock"

@contextlib.asynccontextmanager
async def _board_lock():
    """Hold the board lock for the enclosed block only.

    Use this instead of @_with_board_lock when a tool does a short mutation
    followed by expensive read-only work: memory_onboard joins (must be
    serialized) and then renders a full briefing (must not hold the lock).

    NOT REENTRANT. flock is per open file description and this opens a fresh
    fd each time, so a locked block nested inside another locked block on the
    same process deadlocks permanently. Never use inside a @_with_board_lock
    function, and never call a @_with_board_lock tool from inside this block.
    """
    if fcntl is None:
        # Windows: no flock. Same graceful degradation as the decorator.
        yield
        return
    fd = os.open(_board_lock_path(), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def _with_board_lock(fn):
    @functools.wraps(fn)
    async def _locked(*args, **kwargs):
        if fcntl is None:
            # Windows: no flock. Behaviour degrades to pre-lock semantics
            # (last-write-wins on simultaneous ticket mutations) instead of
            # crashing the whole server on import. Single-instance use is
            # unaffected; multi-instance Windows boards keep the old risk.
            return await fn(*args, **kwargs)
        async with _board_lock():
            return await fn(*args, **kwargs)
    return _locked


def _ensure():
    STORE.ensure()

def _load(fp):
    return STORE.load(fp)

def _save(fp, data):
    STORE.save(fp, data)

def _local_now() -> datetime:
    return datetime.now().astimezone()

def _now(): return _local_now().isoformat()
def _id(): return secrets.token_hex(6)

# Paths
def _mem_p(): return MEMORY_DIR / "memories.json"
def _agt_p(): return MEMORY_DIR / "agents.json"
def _sta_p(): return MEMORY_DIR / "state.json"
def _prj_p(): return MEMORY_DIR / "project.json"

def _load_mem(): return _load(_mem_p()).get("entries", [])
def _save_mem(e): _save(_mem_p(), {"entries": e})
def _load_agt(): return _load(_agt_p())
def _save_agt(a): _save(_agt_p(), a)
def _load_sta(): return _load(_sta_p())
def _save_sta(s): _save(_sta_p(), s)
def _load_prj(): return _load(_prj_p())
def _save_prj(p): _save(_prj_p(), p)

def _mark_prev_kia(exclude=None, platform=None, agent_name=None):
    """Legacy no-op.

    Older On Board builds treated a new agent on the same platform as replacing
    the previous one. That breaks parallel workers, especially when three Codex
    or Cursor agents work different tickets at the same time. KIA is now idle
    based, explicit, or data-health driven; joining never kills another active
    agent.
    """
    return

def _touch_heartbeat(agent_name: str):
    """Update last_activity for all active records of this agent.

    Caller-held lock: this is a read-modify-write of agents.json and does not
    acquire the board lock itself (flock is not reentrant, so it must not).
    Every call site already holds it — the @_with_board_lock tools directly,
    memory_wait_for_event through its locked heartbeat closure.
    """
    agents = _load_agt(); changed = False
    for a in agents.values():
        if a.get("agent_name") == agent_name and a.get("status") == AgentStatus.ACTIVE:
            a["last_activity"] = time.time()
            changed = True
    if changed: _save_agt(agents)

_last_sweep_ts = 0
_SWEEP_MIN_INTERVAL = 30  # debounce: max once per 30s

def _lazy_kia_sweep():
    """Auto-KIA agents idle longer than IDLE_KIA_MIN. Debounced.

    Caller-held lock, like _touch_heartbeat: it read-modify-writes agents.json
    and must not acquire the board lock itself. Call sites: _join_agent_session
    (under memory_agent_join / memory_onboard), memory_get_briefing,
    memory_status, memory_list_tickets — each takes a short lock around it.
    """
    global _last_sweep_ts
    if time.time() - _last_sweep_ts < _SWEEP_MIN_INTERVAL:
        return
    _last_sweep_ts = time.time()
    agents = _load_agt(); changed = False; now = time.time()
    for a in agents.values():
        if a.get("status") != AgentStatus.ACTIVE:
            continue
        idle_sec = now - a.get("last_activity", 0)
        if idle_sec > IDLE_KIA_MIN * 60:
            a["status"] = AgentStatus.KIA
            a["kia_at"] = _now()
            a["kia_reason"] = f"idle_{int(idle_sec // 60)}min"
            changed = True
    if changed: _save_agt(agents)

def _require_joined(agent_name: str) -> Optional[str]:
    """Check if agent has joined. Returns error message if not, None if OK."""
    agents = _load_agt()
    for a in agents.values():
        if a.get("agent_name") == agent_name and a.get("status") == AgentStatus.ACTIVE:
            return None
    return (
        f"⛔ NOT ON BOARD: Agent `{agent_name}` has not joined this project.\n\n"
        f"**Get On Board** — follow these steps IN ORDER:\n"
        f"1. `memory_onboard(agent_name='{agent_name}', agent_platform='...')` — join and read compact current context\n"
        f"2. Then call the write/ticket/checkpoint tool again.\n\n"
        f"Bootstrap-only tools like `memory_get_briefing(mode='brief')` and `memory_doctor()` remain safe before onboarding."
    )

def _active_agent_info(agent_name: str) -> Optional[dict]:
    for agent in _load_agt().values():
        if agent.get("agent_name") == agent_name and agent.get("status") == AgentStatus.ACTIVE:
            return agent
    return None

def _resolve_active_actor(agent_name: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Resolve a mutating tool actor without guessing in multi-agent sessions."""
    if agent_name:
        joined_error = _require_joined(agent_name)
        if joined_error:
            return None, joined_error
        return agent_name, None

    active_agents = [
        a for a in _load_agt().values()
        if a.get("status") == AgentStatus.ACTIVE and a.get("agent_name")
    ]
    active_names = sorted({a["agent_name"] for a in active_agents})
    if len(active_names) == 1:
        return active_names[0], None
    if len(active_names) > 1:
        return None, (
            "⛔ agent_name is required because multiple active agents are on board: "
            + ", ".join(f"`{name}`" for name in active_names)
        )
    return None, "⛔ agent_name is required. Call `memory_onboard` first, then retry."

def _agent_role_value(agent: Optional[dict]) -> str:
    if not agent:
        return AgentRole.UTILITY.value
    return _normalize_agent_role(agent.get("agent_role"))

def _normalize_agent_role(role: object) -> str:
    value = _enum_value(role)
    normalized = str(value or AgentRole.UTILITY.value).strip().lower()
    normalized = normalized.replace(" ", "-")
    normalized = AGENT_ROLE_ALIASES.get(normalized, normalized)
    if normalized in KNOWN_AGENT_ROLES:
        return normalized
    return AgentRole.UTILITY.value

def _on_board_protocol_xml() -> str:
    return "\n".join([
        "<on_board_protocol>",
        "  <required_first_call>memory_onboard</required_first_call>",
        "  <agent_identity>Use a stable agent_name. Do not include dates, model names, or session ids.</agent_identity>",
        "  <write_policy>Write after meaningful actions only.</write_policy>",
        "  <ticket_policy>Ticket mutations require an onboarded agent session.</ticket_policy>",
        "  <handoff_policy>Always handoff before leaving.</handoff_policy>",
        "  <a2a_policy>To wait for peers, park in memory_wait_for_event and re-arm after every return. Submit with stay_active=true when you need the verdict. Never review your own executed work without allow_self_review.</a2a_policy>",
        "</on_board_protocol>",
    ])

# ── Tiered Memory Engine ────────────────────────────────
def _archive_p(): return MEMORY_DIR / "archive.json"
def _digests_p(): return MEMORY_DIR / "digests.json"

def _load_archive(): return _load(_archive_p()).get("entries", [])
def _save_archive(e): _save(_archive_p(), {"entries": e})
def _load_digests(): return _load(_digests_p()).get("digests", [])
def _save_digests(d): _save(_digests_p(), {"digests": d})

def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for English."""
    return len(text) // 4

def _compact_line(text: str, max_chars: int) -> str:
    """Single-line summary helper for compact briefing surfaces."""
    line = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(line) <= max_chars:
        return line
    return line[: max_chars - 1].rstrip() + "…"

def _pinned_summary(title: str, content: str, explicit: Optional[str] = None) -> str:
    """Summary shown in compact/onboard surfaces; raw content remains canonical."""
    source = explicit or content or title
    return _compact_line(source, PINNED_SUMMARY_MAX_CHARS)

def _finalize_memory_entry(entry: dict, pinned_summary: Optional[str] = None) -> dict:
    """Normalize memory entry metadata before saving without mutating raw content."""
    if entry.get("pinned") and not entry.get("pinned_summary"):
        entry["pinned_summary"] = _pinned_summary(entry.get("title", ""), entry.get("content", ""), pinned_summary)
    return entry

def _unpin_memory_entry(entry: dict, actor: str, reason: Optional[str] = None) -> None:
    """Demote a memory in-place while retaining its audit record."""
    entry["pinned"] = False
    entry.pop("pinned_summary", None)
    entry["priority"] = 1
    entry["unpinned_by"] = actor
    entry["unpinned_at"] = _now()
    if reason:
        entry["unpin_reason"] = reason

def _demote_rejection_warnings(mem: list, ticket_id: str, resolution: str, actor: str) -> bool:
    """Demote only structured, auto-generated rejection warnings for a ticket.

    Keyed on the 'auto-rejection' tag plus related_tickets, never on the title
    string: a human's hand-written warning about the same ticket is not the
    board's to demote, and title matching cannot tell the two apart.

    FORWARD-ONLY BY DESIGN, no backfill. Rejection warnings written before the
    tag existed carry ['ticket', 'rejected'] and no related_tickets, so they are
    indistinguishable from a human's warning and are left pinned. Clear them
    with memory_unpin rather than widening this match, which would mean
    reintroducing exactly the title matching the tag replaced.
    """
    changed = False
    prefix = f"[RESOLVED:{resolution}]"
    for entry in mem:
        if not entry.get("pinned") or "auto-rejection" not in entry.get("tags", []):
            continue
        if ticket_id not in entry.get("related_tickets", []):
            continue
        _unpin_memory_entry(entry, actor, f"ticket {ticket_id} reached {resolution}")
        if not str(entry.get("title", "")).startswith(prefix):
            entry["title"] = f"{prefix} {entry.get('title', '')}"
        changed = True
    return changed

def _demote_prior_handoffs(mem: list, agent_name: str, actor: str) -> int:
    """Demote an agent's earlier pinned handoffs when it hands off again.

    Only an agent's newest handoff is a live instruction; the ones before it
    are history. Every handoff surface already selects by memory_type and
    recency (_latest_handoff_lines, the briefing's LATEST HANDOFF block, the
    onboard 'last handoff' line) and the pinned lists explicitly exclude
    handoffs — so `pinned` on a handoff only ever meant 'do not compact me'.
    Left unbounded it is a permanent hot-slot reservation: 33 handoffs, 17 of
    them pinned, on a 50-slot board.

    Keyed on agent_name + memory_type, never on the title string.

    FORWARD-ONLY BY DESIGN, no backfill — same rule as
    _demote_rejection_warnings. Handoffs already on the board stay pinned
    until their author writes another one, or someone clears them with
    memory_unpin.
    """
    demoted = 0
    for entry in mem:
        if entry.get("memory_type") != MemoryType.HANDOFF:
            continue
        if entry.get("agent_name") != agent_name or not entry.get("pinned"):
            continue
        _unpin_memory_entry(entry, actor, "superseded by a newer handoff")
        demoted += 1
    return demoted

def _minutes_ago(ts: object) -> str:
    try:
        return f"{max(0, int((time.time() - float(ts)) // 60))}m"
    except (TypeError, ValueError):
        return "?"

def _count_mem_tokens(memories: list) -> int:
    """Estimate total tokens across all memory entries."""
    total = 0
    for m in memories:
        total += _estimate_tokens(m.get("title", ""))
        total += _estimate_tokens(m.get("content", ""))
    return total

def _rank_memory_hits(query: str, memories: list) -> list:
    """Rank memory hits by relevance, then recency.

    This intentionally stays local and deterministic. It improves keyword search
    without introducing a vector backend or changing the JSON source of truth.
    """
    q = query.lower().strip()
    terms = [t for t in q.split() if t]
    now = time.time()
    type_weight = {
        "blocker": 8,
        "warning": 7,
        "decision": 6,
        "handoff": 6,
        "checkpoint": 4,
        "todo": 4,
        "discovery": 3,
        "context": 2,
        "file_change": 2,
        "progress": 1,
    }
    ranked = []

    for m in memories:
        title = str(m.get("title", "")).lower()
        content = str(m.get("content", "")).lower()
        tags = " ".join(m.get("tags", [])).lower()
        agent = str(m.get("agent_name", "")).lower()
        files = " ".join(m.get("related_files", [])).lower()
        haystack = f"{title} {content} {tags} {agent} {files}"

        if q not in haystack and not any(t in haystack for t in terms):
            continue

        score = 0
        if q in title: score += 18
        if q in tags: score += 14
        if q in files: score += 12
        if q in agent: score += 8
        if q in content: score += 6

        for term in terms:
            if term in title: score += 5
            if term in tags: score += 4
            if term in files: score += 4
            if term in content: score += 1

        score += type_weight.get(m.get("memory_type", ""), 0)
        score += int(m.get("priority", 0)) * 3
        if m.get("pinned"):
            score += 8

        age_hours = (now - m.get("timestamp", 0)) / 3600 if m.get("timestamp") else 9999
        if age_hours <= 24:
            score += 4
        elif age_hours <= 24 * 7:
            score += 2

        ranked.append((score, m.get("timestamp", 0), m))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return ranked

def _tokenize_for_vector(text: str) -> list:
    return re.findall(r"[a-z0-9_./-]+", text.lower())

def _local_vector(text: str) -> dict:
    vec = {}
    for token in _tokenize_for_vector(text):
        vec[token] = vec.get(token, 0) + 1
    return vec

def _cosine_similarity(a: dict, b: dict) -> float:
    if not a or not b:
        return 0.0
    dot = sum(weight * b.get(token, 0) for token, weight in a.items())
    norm_a = math.sqrt(sum(weight * weight for weight in a.values()))
    norm_b = math.sqrt(sum(weight * weight for weight in b.values()))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)

def _memory_search_text(m: dict) -> str:
    return " ".join([
        str(m.get("title", "")),
        str(m.get("content", "")),
        " ".join(m.get("tags", [])),
        str(m.get("agent_name", "")),
        " ".join(m.get("related_files", [])),
        " ".join(m.get("related_tickets", [])),
        str(m.get("memory_type", "")),
    ])

def _enum_value(value):
    return value.value if hasattr(value, "value") else value

def _same_memory_fingerprint(a: dict, params) -> bool:
    return (
        a.get("agent_name") == params.agent_name
        and str(_enum_value(a.get("memory_type"))) == str(_enum_value(params.memory_type))
        and str(a.get("title", "")).strip() == params.title.strip()
        and str(a.get("content", "")).strip() == params.content.strip()
        and sorted(a.get("tags", [])) == sorted(params.tags or [])
        and sorted(a.get("related_files", [])) == sorted(params.related_files or [])
        and sorted(a.get("related_tickets", [])) == sorted(params.related_tickets or [])
    )

def _recent_duplicate_memory(memories: list, params, within_seconds: int = 600) -> Optional[dict]:
    now = time.time()
    for memory in reversed(memories):
        if now - memory.get("timestamp", 0) > within_seconds:
            continue
        if _same_memory_fingerprint(memory, params):
            return memory
    return None

def _local_vector_search(query: str, memories: list) -> list:
    query_vec = _local_vector(query)
    ranked = []
    for m in memories:
        similarity = _cosine_similarity(query_vec, _local_vector(_memory_search_text(m)))
        if similarity <= 0:
            continue
        score = similarity
        score += int(m.get("priority", 0)) * 0.03
        if m.get("pinned"):
            score += 0.08
        ranked.append((score, m.get("timestamp", 0), m))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return ranked

def _ticket_related_memories(ticket: dict, memories: list, limit: int = 8) -> list:
    ticket_id = str(ticket.get("id", "")).lower()
    title_terms = [t for t in _tokenize_for_vector(ticket.get("title", "")) if len(t) > 2]
    desc_terms = [t for t in _tokenize_for_vector(ticket.get("description", "")) if len(t) > 3]
    tags = [str(t).lower() for t in ticket.get("tags", [])]
    files = [str(f).lower() for f in ticket.get("related_files", [])]
    required = [str(f).lower() for f in ticket.get("required_fields", [])]
    ranked = []

    for m in memories:
        text = _memory_search_text(m).lower()
        score = 0
        if ticket_id and ticket_id in text:
            score += 50
        if ticket.get("id") in m.get("related_tickets", []):
            score += 80
        for filename in files:
            if filename and filename in text:
                score += 25
        for tag in tags:
            if tag and tag in text:
                score += 12
        for field in required:
            if field and field in text:
                score += 8
        score += sum(3 for term in title_terms if term in text)
        score += sum(1 for term in desc_terms if term in text)

        if score <= 0:
            continue
        score += int(m.get("priority", 0)) * 3
        if m.get("pinned"):
            score += 5
        ranked.append((score, m.get("timestamp", 0), m))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return ranked[:limit]

def _doctor_data_integrity(agents: dict, tickets: list, memories: list) -> list:
    warnings = []
    active_names = set()
    active_identities = {}

    for agent in agents.values():
        if agent.get("status") != AgentStatus.ACTIVE:
            continue
        name = agent.get("agent_name", "unknown")
        platform = agent.get("agent_platform", "unknown")
        active_names.add(name)
        active_identities.setdefault((name, platform), 0)
        active_identities[(name, platform)] += 1

    for (name, platform), count in active_identities.items():
        if count > 1:
            warnings.append(f"- ⚠️ duplicate active agent identity: `{name}` on `{platform}` ({count} records)")

    active_ticket_statuses = {
        TicketStatus.CLAIMED,
        TicketStatus.IN_PROGRESS,
        TicketStatus.CREATING_REPORT,
        TicketStatus.SUBMITTED,
        TicketStatus.REVIEWING,
        TicketStatus.IN_REVIEW,
    }
    for ticket in tickets:
        status = ticket.get("status")
        claimed_by = ticket.get("claimed_by")
        if status in active_ticket_statuses and claimed_by and claimed_by not in active_names:
            warnings.append(f"- ⚠️ orphaned ticket: `{ticket.get('id', '?')}` claimed by inactive/missing `{claimed_by}`")

        missing = []
        for field in ("target_url", "scope", "required_fields"):
            if not ticket.get(field):
                missing.append(field)
        if missing and status not in (TicketStatus.CLOSED, TicketStatus.CANCELED, TicketStatus.TERMINATED):
            warnings.append(f"- ⚠️ invalid ticket schema: `{ticket.get('id', '?')}` missing {', '.join(missing)}")

    memory_ids = set()
    duplicate_memory_ids = set()
    for memory in memories:
        mid = memory.get("id")
        if not mid:
            continue
        if mid in memory_ids:
            duplicate_memory_ids.add(mid)
        memory_ids.add(mid)
    if duplicate_memory_ids:
        warnings.append(f"- ⚠️ duplicate memory IDs: {', '.join(sorted(duplicate_memory_ids))}")

    return warnings

def _doctor_file(path: Path, label: str, required: bool = True, executable: bool = False, json_file: bool = False) -> tuple:
    if not path.exists():
        display = path.relative_to(PROJECT_ROOT) if path.is_relative_to(PROJECT_ROOT) else path
        if required:
            return "missing", f"- ❌ {label}: missing `{display}`"
        return "optional-missing", f"- ⚪ {label}: not installed `{display}`"
    if executable and not os.access(path, os.X_OK):
        return "warn", f"- ⚠️ {label}: exists but is not executable `{path}`"
    if json_file:
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except Exception as ex:
            return "fail", f"- ❌ {label}: invalid JSON `{path}` ({ex})"
    return "ok", f"- ✅ {label}: ok"

def _doctor_gitignore() -> tuple:
    gi = PROJECT_ROOT / ".gitignore"
    if not gi.exists():
        return "fail", "- ❌ .gitignore: missing"
    content = gi.read_text(encoding="utf-8", errors="replace")
    required = [".agent-mem/"]
    local_only = [".agent/", ".agent-mem-hooks/", ".claude/", ".codex/", ".cursor/", "AGENTS.md", "CLAUDE.md"]
    missing_required = [entry for entry in required if entry not in content]
    missing_local = [entry for entry in local_only if entry not in content]
    if missing_required:
        return "fail", f"- ❌ .gitignore: missing required runtime ignores: {', '.join(missing_required)}"
    if missing_local:
        return "warn", f"- ⚠️ .gitignore: runtime memory ignored; local helper ignores missing: {', '.join(missing_local)}"
    return "ok", "- ✅ .gitignore: runtime/local paths ignored"

def _rule_based_compress(entries: list, error: str = "") -> str:
    """Compress locally by extracting key facts and dropping verbose content."""
    lines = []
    if error:
        lines.append(f"*[Local compaction note: {error[:80]}]*\n")

    by_type = {}
    for e in entries:
        by_type.setdefault(e["memory_type"], []).append(e)

    # Decisions — keep full
    if "decision" in by_type:
        lines.append("## Decisions")
        for d in by_type["decision"]:
            lines.append(f"- **{d['title']}** (`{d['agent_name']}`): {d['content'][:150]}")

    # Progress — compress to one line each
    if "progress" in by_type:
        lines.append("\n## Progress")
        for p in by_type["progress"]:
            lines.append(f"- {p['title']} (`{p['agent_name']}`)")

    # Warnings, blockers — keep
    for t in ("warning", "blocker"):
        if t in by_type:
            lines.append(f"\n## {t.title()}s")
            for w in by_type[t]:
                lines.append(f"- **{w['title']}** (`{w['agent_name']}`): {w['content'][:150]}")

    # File changes — keep
    if "file_change" in by_type:
        lines.append("\n## Files")
        for f in by_type["file_change"]:
            lines.append(f"- {f['title']} (`{f['agent_name']}`)")

    # Discoveries — keep title only
    if "discovery" in by_type:
        lines.append("\n## Discoveries")
        for d in by_type["discovery"]:
            lines.append(f"- {d['title']} (`{d['agent_name']}`)")

    # Everything else — count only
    other_types = set(by_type.keys()) - {"decision","progress","warning","blocker","file_change","discovery","handoff","checkpoint"}
    for t in other_types:
        lines.append(f"\n*{len(by_type[t])} {t} entries compressed*")

    return "\n".join(lines)

def _split_hot_cold(memories: list) -> tuple:
    """Split memories into hot (recent) and cold (old) based on time and count."""
    if len(memories) <= MAX_HOT_ENTRIES:
        return memories, []

    cutoff_time = time.time() - (HOT_WINDOW_HOURS * 3600)

    # Always keep: pinned, handoffs, latest checkpoint
    hot = []
    cold = []

    for m in memories:
        is_protected = (
            m.get("pinned") or
            m["memory_type"] == MemoryType.HANDOFF or
            m.get("priority", 0) >= 2
        )
        is_recent = m.get("timestamp", 0) >= cutoff_time

        if is_protected or is_recent:
            hot.append(m)
        else:
            cold.append(m)

    # If still too many hot, keep only the most recent MAX_HOT_ENTRIES.
    # Rank: pinned first (never evicted), then entries inside the hot window,
    # then priority, then recency. Ranking on priority alone demoted brand-new
    # unpinned entries below week-old priority>=1 handoffs — which is how a
    # freshly written compaction digest ended up in the cold set and was
    # archived by the very memory_compact it was written for.
    if len(hot) > MAX_HOT_ENTRIES:
        hot.sort(
            key=lambda m: (
                1 if m.get("pinned") else 0,
                1 if m.get("timestamp", 0) >= cutoff_time else 0,
                m.get("priority", 0),
                m.get("timestamp", 0),
            ),
            reverse=True,
        )
        overflow = hot[MAX_HOT_ENTRIES:]
        hot = hot[:MAX_HOT_ENTRIES]
        cold = overflow + cold

    return hot, cold

# ── Input Models ────────────────────────────────────────
class ProjectInitInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    description: str = Field(..., description="What this project is about", min_length=1, max_length=1000)
    tech_stack: Optional[str] = Field(default=None, description="Tech stack summary")

class AgentJoinInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., description="Your stable identity — keep the SAME name across sessions. Example: 'claude-main', 'cursor-coder', 'codex-main'. Do NOT put dates or model names in here.", min_length=1, max_length=100)
    agent_platform: str = Field(default="unknown", description="Platform: claude, cursor, codex, claude-code, antigravity, windsurf, other", max_length=50)
    agent_role: str = Field(default=AgentRole.MAIN.value, description="Role: main, lead, planner, worker, tester, reviewer, reporter, subagent, utility. Common aliases like dev/coder/qa/orchestrator are accepted.", max_length=50)
    task_focus: Optional[str] = Field(default=None, description="What you'll work on this session", max_length=500)

class MemoryWriteInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., description="Your agent name — same name you used in memory_onboard or memory_agent_join. Example: cursor-coder", min_length=1, max_length=100)
    memory_type: MemoryType = Field(..., description="One of: decision, progress, blocker, context, handoff, todo, file_change, discovery, warning, checkpoint")
    title: str = Field(..., description="Short one-line summary of what happened", min_length=1, max_length=200)
    content: str = Field(..., description="Detailed description — be specific, include file names and reasoning. Board style: compressed English (agents read this); code/paths/IDs verbatim", min_length=1, max_length=10000)
    tags: Optional[List[str]] = Field(default_factory=list)
    related_files: Optional[List[str]] = Field(default_factory=list)
    related_tickets: Optional[List[str]] = Field(default_factory=list)
    priority: Optional[int] = Field(default=0, ge=0, le=3, description="0=normal 3=critical(auto-pin). 3 means NEVER COMPACT THIS, not merely important — an auto-pinned entry is exempt from compaction forever and competes for the 5 onboarding slots. Use 1-2 for ordinary progress and findings.")
    pinned_summary: Optional[str] = Field(default=None, description="One-line summary for priority=3 pinned memory; raw content is still stored in full", max_length=500)
    retracts: Optional[str] = Field(default=None, description="Memory ID this entry retracts; target is unpinned and linked both ways")

class MemoryUnpinInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., min_length=1, max_length=100)
    memory_id: str = Field(..., min_length=1, max_length=100)
    reason: Optional[str] = Field(default=None, max_length=500)

class MemoryReadInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    memory_type: Optional[MemoryType] = None
    tag: Optional[str] = None
    agent_name: Optional[str] = Field(default=None, description="Filter by who wrote it")
    since_minutes: Optional[int] = Field(default=None, ge=1)
    pinned_only: bool = Field(default=False, description="Only auto-pinned (priority=3) entries. Use this when onboarding reports that the pinned digest is over budget, so you can see everything competing for the 5 slots and consolidate.")
    limit: Optional[int] = Field(default=50, ge=1, le=500)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

class CheckpointInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., min_length=1, max_length=100)
    summary: str = Field(..., min_length=1, max_length=5000)
    remaining_tasks: Optional[List[str]] = Field(default_factory=list)
    active_branch: Optional[str] = None
    blockers: Optional[List[str]] = Field(default_factory=list)

class HandoffInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., min_length=1, max_length=100)
    summary: str = Field(..., min_length=1, max_length=5000)
    next_steps: List[str] = Field(..., min_length=1)
    warnings: Optional[List[str]] = Field(default_factory=list)
    files_modified: Optional[List[str]] = Field(default_factory=list)
    files_created: Optional[List[str]] = Field(default_factory=list)

class BriefingInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    mode: Optional[BriefingMode] = Field(default=BriefingMode.NORMAL, description="Briefing workflow mode: brief, normal, deep, or handoff-only")
    ticket_id: Optional[str] = Field(default=None, description="Focus briefing on one ticket ID")
    focus_area: Optional[str] = None
    include_full_history: Optional[bool] = False
    token_budget: Optional[int] = Field(default=None, description="Max tokens for briefing output. Overrides mode default.", ge=500, le=50000)
    suppress_protocol: Optional[bool] = Field(default=False, description="Hide the mandatory protocol footer when another tool already handles onboarding")

class OnboardInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., description="Your stable identity — keep the SAME name across sessions. Example: 'claude-main', 'cursor-coder', 'codex-main'.", min_length=1, max_length=100)
    agent_platform: str = Field(default="unknown", description="Platform: claude, cursor, codex, claude-code, antigravity, windsurf, other", max_length=50)
    agent_role: str = Field(default=AgentRole.MAIN.value, description="Role: main, lead, planner, worker, tester, reviewer, reporter, subagent, utility. Common aliases like dev/coder/qa/orchestrator are accepted.", max_length=50)
    task_focus: Optional[str] = Field(default=None, description="What you'll work on this session", max_length=500)
    mode: Optional[BriefingMode] = Field(default=BriefingMode.NORMAL, description="Briefing workflow mode")
    ticket_id: Optional[str] = Field(default=None, description="Optional ticket ID to focus the briefing")
    focus_area: Optional[str] = Field(default=None, description="Optional topic/file/area to focus the briefing", max_length=500)
    token_budget: Optional[int] = Field(default=None, description="Max tokens for briefing output. Overrides mode default.", ge=500, le=50000)
    include_tickets: Optional[bool] = Field(default=True, description="Include open ticket queue after the briefing")
    include_health: Optional[bool] = Field(default=True, description="Include data-integrity warnings after the briefing")

class SearchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    query: str = Field(..., min_length=1, max_length=200)
    limit: Optional[int] = Field(default=20, ge=1, le=100)

class VectorSearchInput(SearchInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    backend: Optional[VectorBackend] = Field(default=None, description="Override AGENT_MEM_VECTOR_BACKEND. Supported: none, local")

class MemoryLinksInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    ticket_id: Optional[str] = Field(default=None, description="Focus links on one ticket ID")
    agent_name: Optional[str] = Field(default=None, description="Focus links on one agent")
    file: Optional[str] = Field(default=None, description="Focus links on one related file")
    include_archive: Optional[bool] = Field(default=False, description="Include archived memories in link analysis")
    limit: Optional[int] = Field(default=20, ge=1, le=100)

class UpdateStateInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    key: str = Field(..., min_length=1, max_length=100)
    value: str = Field(..., max_length=5000)
    agent_name: Optional[str] = Field(default=None, max_length=100)

class CompactInput(BaseModel):
    """Compact old memories into digests to save tokens."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: Optional[str] = Field(default=None, description="Who is running the compaction", max_length=100)
    force: Optional[bool] = Field(default=False, description="Force compaction even if under threshold")

class BootstrapInput(BaseModel):
    """Bootstrap memory for an existing project by scanning the codebase."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., description="Your agent name doing the bootstrap", min_length=1, max_length=100)
    description: str = Field(..., description="Project description", min_length=1, max_length=1000)
    tech_stack: Optional[str] = Field(default=None, description="Tech stack")
    scan_readme: Optional[bool] = Field(default=True, description="Read README.md/README for context")
    scan_git: Optional[bool] = Field(default=True, description="Scan recent git log for history")
    scan_structure: Optional[bool] = Field(default=True, description="Scan directory structure")
    scan_config: Optional[bool] = Field(default=True, description="Read package.json, pyproject.toml, etc. for tech stack")
    extra_context: Optional[str] = Field(default=None, description="Any additional context you want to seed", max_length=5000)
    current_task: Optional[str] = Field(default=None, description="What the project should work on next", max_length=1000)
    known_warnings: Optional[List[str]] = Field(default_factory=list, description="Gotchas you already know about")

# ── Tools ───────────────────────────────────────────────

def _join_agent_session(agent_name: str, agent_platform: str, agent_role: str, task_focus: Optional[str]) -> tuple[str, bool, dict]:
    """Register or refresh an active agent and return the updated registry.

    Caller-held lock: both callers serialize this against every other board
    mutation (memory_agent_join via @_with_board_lock, memory_onboard via an
    explicit _board_lock() around the join alone). The sweep and the registry
    write below run under that same lock.
    """
    _lazy_kia_sweep()
    agents = _load_agt()
    existing_aid = next(
        (k for k, v in agents.items()
         if v.get("agent_name") == agent_name
         and v.get("agent_platform") == agent_platform
         and v.get("status") == AgentStatus.ACTIVE),
        None
    )
    rejoined = existing_aid is not None
    if rejoined:
        aid = existing_aid
        agents[aid]["agent_role"] = _normalize_agent_role(agent_role)
        agents[aid]["task_focus"] = task_focus
        agents[aid]["last_activity"] = time.time()
    else:
        aid = f"{agent_platform}-{_id()}"
        agents[aid] = {
            "agent_name": agent_name,
            "agent_platform": agent_platform,
            "agent_role": _normalize_agent_role(agent_role),
            "task_focus": task_focus,
            "status": AgentStatus.ACTIVE,
            "joined_at": _now(),
            "last_activity": time.time(),
            "memories_written": 0,
        }
    _save_agt(agents)
    return aid, rejoined, agents

def _latest_handoff_lines(memories: list) -> tuple[Optional[dict], list[str]]:
    handoffs = sorted(
        [m for m in memories if m.get("memory_type") == MemoryType.HANDOFF],
        key=lambda m: m.get("timestamp", 0),
        reverse=True,
    )
    if not handoffs:
        return None, []
    lines = []
    for raw in str(handoffs[0].get("content", "")).splitlines():
        text = raw.strip()
        if not text or text.startswith("##") or text.startswith("*") or text == "---":
            continue
        if re.match(r"^\d+\.\s+(Reviewer|Approve|Reject)", text) and len(lines) >= 2:
            continue
        lines.append(_compact_line(text, ONBOARD_STATUS_MAX_CHARS))
        if len(lines) >= 2:
            break
    return handoffs[0], lines

def _dedup_recent_kia(agents: dict) -> list[dict]:
    recent = sorted(
        [a for a in agents.values() if a.get("status") == AgentStatus.KIA],
        key=lambda a: _agent_activity_ts(a),
        reverse=True,
    )
    seen = set()
    deduped = []
    for agent in recent:
        key = (agent.get("agent_name"), agent.get("agent_platform"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(agent)
        if len(deduped) >= ONBOARD_KIA_LIMIT:
            break
    return deduped

def _onboard_ticket_groups(tickets: list, agent_name: str, agent_role: str) -> tuple[list, list, list]:
    """Split active tickets into (active, assigned-to-you, open queue).

    Assignment is EXACT and case-sensitive on `assigned_to`/`claimed_by`. The
    old substring test on agent_platform meant a ticket addressed to `cursor`
    was reported as the assignment of every agent whose platform was `cursor` —
    `cursor-coder`, `cursor-reviewer`, anyone spawning for the occasion — so
    "assigned to cursor" was a broadcast, not an assignment. Names are the
    unit of assignment everywhere else (ticket_roles.may_claim is exact too);
    this is the same rule, applied to the onboarding view.
    """
    active_statuses = {
        TicketStatus.OPEN,
        TicketStatus.CLAIMED,
        TicketStatus.IN_PROGRESS,
        TicketStatus.CREATING_REPORT,
        TicketStatus.SUBMITTED,
        TicketStatus.REVIEWING,
        TicketStatus.IN_REVIEW,
        TicketStatus.REJECTED,
    }
    active = [t for t in tickets if t.get("status") in active_statuses]
    assigned = []
    role = _normalize_agent_role(agent_role)
    for ticket in active:
        status = ticket.get("status")
        if ticket.get("assigned_to") == agent_name or ticket.get("claimed_by") == agent_name:
            assigned.append(ticket)
        elif (
            role in COORDINATOR_ROLES
            and status in (TicketStatus.SUBMITTED, TicketStatus.REVIEWING, TicketStatus.IN_REVIEW)
            and ticket.get("claimed_by") != agent_name
        ):
            # A coordinator's own submitted work is not pending THEIR review —
            # only work another executor handed up for adjudication is.
            assigned.append(ticket)
    assigned_ids = {id(t) for t in assigned}
    queue = [t for t in active if id(t) not in assigned_ids]
    priority_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    sorter = lambda t: (priority_order.get(t.get("priority"), 9), -t.get("timestamp", 0))
    return active, sorted(assigned, key=sorter), sorted(queue, key=sorter)

def _ticket_summary_line(ticket: dict) -> str:
    return f"`{ticket.get('id')}` ({ticket.get('status', '?')}): {_compact_line(ticket.get('title', 'Untitled'), 75)}"

def _onboard_pinned(memories: list) -> tuple[list[dict], int]:
    """Top pinned entries for onboarding, plus how many were cut.

    'discovery' used to be missing from type_order, so it scored 9 and always
    sorted last: on a board with five pinned blockers/warnings/decisions EVERY
    discovery was invisible. Worse, a retraction is naturally written as a
    discovery while the false alarm it withdraws is a warning, so a wrong claim
    structurally outranked its own correction. Discoveries now rank above
    checkpoints, and the caller is told the hidden count so the digest can
    never quietly drop knowledge.
    """
    type_order = {"blocker": 0, "warning": 1, "decision": 2,
                  "discovery": 3, "checkpoint": 4}
    pinned = [m for m in memories if m.get("pinned") and m.get("memory_type") != MemoryType.HANDOFF]
    ordered = sorted(
        pinned,
        key=lambda m: (type_order.get(m.get("memory_type"), 9), -m.get("timestamp", 0)),
    )
    return ordered[:ONBOARD_PINNED_LIMIT], max(0, len(ordered) - ONBOARD_PINNED_LIMIT)

def _format_compact_onboard(params: OnboardInput, aid: str, rejoined: bool, agents: dict) -> str:
    prj = _load_prj()
    mem = _load_mem()
    tickets = _load_ticket_index()
    role = _normalize_agent_role(params.agent_role)
    active_others = sorted(
        [a for a in agents.values()
         if a.get("status") == AgentStatus.ACTIVE
         and not (a.get("agent_name") == params.agent_name and a.get("agent_platform") == params.agent_platform)],
        key=lambda a: _agent_activity_ts(a),
        reverse=True,
    )
    latest_handoff, handoff_lines = _latest_handoff_lines(mem)
    active_tickets, assigned_tickets, queue_tickets = _onboard_ticket_groups(tickets, params.agent_name, role)
    warnings = _doctor_data_integrity(agents, tickets, mem) if params.include_health else []
    project_name = Path(str(prj.get("project_root") or PROJECT_ROOT)).name or PROJECT_ROOT.name

    lines = [
        _on_board_protocol_xml(),
        "",
        f"# On Board: `{params.agent_name}`",
        f"Platform: `{params.agent_platform}` | Role: `{role}` | Project: `{project_name}`",
        "",
        "## Join",
        f"- {'Rejoined' if rejoined else 'Session active'} for `{params.agent_name}`.",
        f"- Session id: `{aid}`.",
        f"- Use `agent_name=\"{params.agent_name}\"` on writes, ticket mutations, checkpoints, and handoff.",
    ]
    if params.task_focus:
        lines.append(f"- Agenda: {_compact_line(params.task_focus, 120)}")
    if params.agent_name == params.agent_platform or len(params.agent_name) < 5 or params.agent_name[0].isupper():
        lines.append("- Naming tip: use a stable lowercase role name; avoid dates, model names, and session ids.")

    lines.extend(["", "## Active Agents / Collision Check"])
    if active_others:
        for agent in active_others[:5]:
            focus = _compact_line(agent.get("task_focus") or "no agenda recorded", 90)
            lines.append(f"- `{agent.get('agent_name')}` ({agent.get('agent_platform')}, {agent.get('agent_role', 'main')}): {focus}; idle ~{_minutes_ago(agent.get('last_activity'))}")
    else:
        lines.append("- No other active agents recorded.")

    lines.extend(["", "## Recent KIA / Left Agents"])
    recent_kia = _dedup_recent_kia(agents)
    if recent_kia:
        for agent in recent_kia:
            reason = agent.get("kia_reason") or "kia"
            lines.append(f"- `{agent.get('agent_name')}` ({agent.get('agent_platform')}): {reason}; ~{_minutes_ago(_agent_activity_ts(agent))} ago")
    else:
        lines.append("- None recent.")

    lines.extend(["", "## Project Brief"])
    lines.append(_compact_line(prj.get("description") or "No project description recorded.", ONBOARD_PROJECT_MAX_CHARS))

    lines.extend(["", "## Current Status"])
    if latest_handoff:
        lines.append(f"Latest handoff: `{_compact_line(latest_handoff.get('title', 'Handoff'), 90)}` from `{latest_handoff.get('agent_name', '?')}`.")
        for text in handoff_lines:
            lines.append(f"- {text}")
    else:
        lines.append("- No handoff recorded.")
    if params.focus_area:
        lines.append(f"- Focus requested: {_compact_line(params.focus_area, 120)}")

    if params.include_tickets:
        lines.extend(["", "## Open Tickets", f"- Active ticket count: {len(active_tickets)}"])
        if params.ticket_id:
            focus = next((t for t in active_tickets if t.get("id") == params.ticket_id), None)
            lines.append(f"- Focus ticket: {_ticket_summary_line(focus) if focus else f'`{params.ticket_id}` not found in active queue'}")
        if assigned_tickets:
            lines.append("- Pending/assigned for you:")
            for ticket in assigned_tickets[:ONBOARD_ASSIGNED_TICKET_LIMIT]:
                lines.append(f"  - {_ticket_summary_line(ticket)}")
            if len(assigned_tickets) > ONBOARD_ASSIGNED_TICKET_LIMIT:
                lines.append(f"  - ... {len(assigned_tickets) - ONBOARD_ASSIGNED_TICKET_LIMIT} more; call `memory_list_tickets`.")
        else:
            lines.append("- Pending/assigned for you: none")
        if queue_tickets:
            lines.append("- Open queue top:")
            for ticket in queue_tickets[:ONBOARD_QUEUE_TICKET_LIMIT]:
                lines.append(f"  - {_ticket_summary_line(ticket)}")
            if len(queue_tickets) > ONBOARD_QUEUE_TICKET_LIMIT:
                lines.append(f"  - ... {len(queue_tickets) - ONBOARD_QUEUE_TICKET_LIMIT} more; call `memory_list_tickets`.")

    pinned, pinned_hidden = _onboard_pinned(mem)
    lines.extend(["", "## Pinned Critical Memory"])
    if pinned:
        for memory in pinned:
            summary = memory.get("pinned_summary") or _pinned_summary(memory.get("title", ""), memory.get("content", ""))
            lines.append(f"- [{str(memory.get('memory_type', '?')).upper()}] {_compact_line(memory.get('title', ''), 70)}: {_compact_line(summary, 110)}")
        if pinned_hidden:
            # Silent truncation is how a board rots: entries stay pinned
            # forever, priority=3 gets used as "this matters" instead of
            # "never compact this", and knowledge falls off the bottom unseen.
            lines.append(
                f"- \u26a0\ufe0f **{pinned_hidden} more pinned {'entry' if pinned_hidden == 1 else 'entries'} NOT shown**"
                f" (showing {len(pinned)} of {len(pinned) + pinned_hidden})."
                " The pinned digest is over budget, so act before starting work:"
                " call `memory_read(pinned_only=true)` to see them all, fold anything"
                " still true into ONE consolidated entry, and demote the rest"
                " (resolved rejections, retracted warnings, superseded checkpoints)."
                " priority=3 means *never compact this*, not *this is important*."
            )
    else:
        lines.append("- None.")

    if params.include_health:
        lines.extend(["", "## Data Health"])
        if warnings:
            lines.append(f"- {len(warnings)} warning(s); call `memory_doctor` for details.")
        else:
            lines.append("- OK")

    lines.extend([
        "",
        "## Where Details Live",
        "- Full context/digests/history: `memory_get_briefing(mode=\"normal\")` or `mode=\"deep\"`.",
        "- Ticket details/claim/review: `memory_list_tickets`, `memory_claim_ticket`, `memory_review_ticket`.",
        "- Recent memory/search/linkage: `memory_read`, `memory_search`, `memory_links`.",
        "- Setup/data/token issues: `memory_doctor`, `memory_status`, `memory_token_usage`.",
        "",
        "## Next Commands",
        "- `memory_get_briefing(mode=\"normal\")` only when you need more context.",
        "- `memory_list_tickets` before ticket work.",
        "- `memory_write` only after meaningful changes.",
        "- `memory_handoff` before leaving.",
    ])
    return "\n".join(lines)

@mcp.tool(name="memory_init", annotations=ToolAnnotations(title="Initialize Project Memory", read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
@_with_board_lock
async def memory_init(params: ProjectInitInput) -> str:
    """Initialize .agent-mem/ in the project root. Call once per project. Safe to re-call."""
    _ensure()
    prj = _load_prj()
    if prj:
        return f"Already initialized at `{MEMORY_DIR}`\n**Description**: {prj.get('description')}\nUse `memory_onboard` to join and catch up."
    prj = {"description": params.description, "tech_stack": params.tech_stack, "project_root": str(PROJECT_ROOT), "created_at": _now()}
    _save_prj(prj); _save_mem([]); _save_agt({}); _save_sta({})
    return f"✅ Initialized at `{MEMORY_DIR}`\n**Project**: {PROJECT_ROOT.name}\n**Description**: {params.description}\n**Tech**: {params.tech_stack or 'N/A'}\n\nNext: `memory_onboard`"

@mcp.tool(name="memory_agent_join", annotations=ToolAnnotations(title="Register as Active Agent", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_agent_join(params: AgentJoinInput) -> str:
    """Register as an active agent.

    Multiple active agents may share a platform. Use ticket claims and roles to
    prevent work collisions.
    Your agent_name is stamped on EVERY write for traceability."""
    prj = _load_prj()
    if not prj: return "Error: Not initialized. Call `memory_init` first."
    aid, rejoined, agents = _join_agent_session(
        params.agent_name,
        params.agent_platform,
        params.agent_role,
        params.task_focus,
    )
    status_line = "🔄 **Rejoined**" if rejoined else "🟢 **On Board**"
    lines = [f"{status_line}: `{params.agent_name}` ({params.agent_platform})", f"ID: `{aid}`", ""]
    # Naming warning
    if params.agent_name == params.agent_platform or len(params.agent_name) < 5 or params.agent_name[0].isupper():
        lines.append("⚠️ **Naming tip**: Use a stable lowercase role name like `claude-main`, `cursor-coder`, or `codex-reviewer`. Do not include dates, model names, or session IDs.\n")
    # Show currently active agents
    active_others = {k:v for k,v in agents.items() if k != aid and v.get("status") == AgentStatus.ACTIVE}
    if active_others:
        lines.append("🌐 **Co-active agents**:")
        for k,v in active_others.items():
            role = v.get("agent_role", "main")
            lines.append(f"  🟢 `{v['agent_name']}` ({v['agent_platform']}, {role})")
        lines.append("")
    # Show recent agents (bounded for context)
    prev = sorted(
        [(k,v) for k,v in agents.items() if k != aid and v.get("status") != AgentStatus.ACTIVE],
        key=lambda x: x[1].get("last_activity", 0), reverse=True
    )[:AGENT_HISTORY_LIMIT]
    if prev:
        lines.append("📜 **Recent agents**:")
        for k,v in prev:
            e = {"active":"🟢","kia":"💀","completed":"✅","handed_off":"🤝"}.get(v.get("status",""),"❓")
            lines.append(f"  {e} `{v['agent_name']}` ({v['agent_platform']}) — {v['status']}")
        lines.append("")
    mem = _load_mem()
    ho = [m for m in mem if m["memory_type"] == MemoryType.HANDOFF]
    if ho: lines.append(f"🤝 Last handoff from `{ho[-1]['agent_name']}` — read the briefing!\n")
    # Show tickets this agent may actually pick up. "Waiting for you" must mean
    # claimable: ticket_roles.may_claim is the gate memory_claim_ticket enforces,
    # and the old platform-substring test here advertised work addressed to
    # `cursor` to every agent on the cursor platform — an invitation to a claim
    # the gate then refused. Only open tickets are claimable at all.
    tickets = _load_ticket_index()
    is_coord = _agent_role_value(_active_agent_info(params.agent_name)) in COORDINATOR_ROLES
    my_tickets = [
        t for t in tickets
        if _status_str(t.get("status")) == TicketStatus.OPEN.value
        and ticket_roles.may_claim(params.agent_name, t, is_coordinator=is_coord)
    ]
    if my_tickets:
        pri_emoji = {"low":"🟢","medium":"🟡","high":"🟠","critical":"🔴"}
        lines.append(f"🎫 **{len(my_tickets)} ticket(s) waiting for you!**")
        for t in my_tickets:
            pe = pri_emoji.get(t["priority"],"⚪")
            rej = f" ⚠️ rejected {t['rejection_count']}x" if t.get("rejection_count") else ""
            lines.append(f"  {pe} `{t['id']}` — {t['title']} (from `{t['created_by']}`){rej}")
        lines.append("Use `memory_list_tickets` for details, `memory_claim_ticket` to start.\n")
    lines += ["⚡ **Protocol**:", "1. `memory_get_briefing` — read context NOW if you did not call `memory_onboard`",
              "2. `memory_write` — after significant actions", "3. `memory_checkpoint` — every 10-15 min",
              "4. `memory_handoff` — before leaving", f"5. Always use agent_name=`{params.agent_name}`"]
    return "\n".join(lines)

@mcp.tool(name="memory_onboard", annotations=ToolAnnotations(title="On Board Agent Session", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
async def memory_onboard(params: OnboardInput) -> str:
    """Compact session entrypoint: join, collision-check, and show current working context."""
    if not _load_prj():
        return "No .agent-mem/ found. Run `memory_init`."

    # Locked: _join_agent_session read-modify-writes agents.json — the same
    # mutation memory_agent_join takes the board lock for. Two doors onto one
    # write, and this was the unlocked one, reached by every agent's first
    # call. Only the join sits inside the lock: the briefing render below
    # reads memories, digests and tickets, and holding the lock across it
    # would stall every ticket mutation on the board for the whole render.
    async with _board_lock():
        aid, rejoined, agents = _join_agent_session(
            params.agent_name,
            params.agent_platform,
            params.agent_role,
            params.task_focus,
        )
    return _format_compact_onboard(params, aid, rejoined, agents)

@mcp.tool(name="memory_write", annotations=ToolAnnotations(title="Write Memory", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
# memory_write read-modify-writes memories.json; tmp+rename makes only the
# swap atomic, not the RMW, so two concurrent writers can lose one. Observed
# live 2026-07-31: a write timed out and had to be checked with memory_search
# before retrying. The board lock now guards every read-modify-write of a
# shared board file (memories.json, agents.json, state.json, the ticket
# index), so the same one lock covers write/checkpoint/handoff/compact/unpin
# and the ticket tools. It is coarser than a per-file lock; the storage
# refactor (decision 97bef7f13b34) can split it, but until then one lock is
# what keeps the RMWs honest.
@_with_board_lock
async def memory_write(params: MemoryWriteInput) -> str:
    """Write a memory entry stamped with your agent_name."""
    err = _require_joined(params.agent_name)
    if err: return err
    _touch_heartbeat(params.agent_name)
    mem = _load_mem()
    retracted = None
    if params.retracts:
        retracted = next((m for m in mem if m.get("id") == params.retracts), None)
        if retracted is None:
            return f"❌ Cannot retract memory `{params.retracts}`: target not found. No changes made."
    duplicate = _recent_duplicate_memory(mem, params)
    if duplicate:
        return (
            f"⚠️ Duplicate skipped: `{duplicate['id']}` by **{params.agent_name}**\n"
            f"Exact same memory was written recently. Link to the existing entry instead of adding noise.\n"
            f"**{duplicate['title']}**"
        )
    priority = params.priority or 0
    is_pinned = priority >= 3
    entry_id = _id()
    entry = {"id": entry_id, "agent_name": params.agent_name, "memory_type": params.memory_type,
             "title": params.title, "content": params.content, "tags": params.tags or [],
             "related_files": params.related_files or [], "related_tickets": params.related_tickets or [],
             "priority": priority,
             "pinned": is_pinned, "created_at": _now(), "timestamp": time.time()}
    if retracted:
        # Same demotion helper the unpin tool uses, so a retracted entry gets
        # the same unpinned_by/unpinned_at audit as one demoted by hand.
        # Retraction keeps its own fields too: they say WHICH entry supersedes
        # this one, which the unpin fields cannot express.
        _unpin_memory_entry(retracted, params.agent_name, f"retracted by {entry_id}")
        if not str(retracted.get("title", "")).startswith("[RETRACTED]"):
            retracted["title"] = f"[RETRACTED] {retracted.get('title', '')}"
        retracted["retracted_by"] = entry_id
        retracted["retracted_at"] = _now()
        entry["retracts"] = retracted["id"]
    mem.append(_finalize_memory_entry(entry, params.pinned_summary)); _save_mem(mem)
    agents = _load_agt()
    for a in agents.values():
        if a.get("agent_name") == params.agent_name and a.get("status") == AgentStatus.ACTIVE:
            a["memories_written"] = a.get("memories_written",0) + 1; a["last_activity"] = time.time(); break
    _save_agt(agents)
    e = {"decision":"🏛️","progress":"✅","blocker":"🚫","context":"📖","handoff":"🤝","todo":"📝","file_change":"📁","discovery":"💡","warning":"⚠️","checkpoint":"💾"}.get(params.memory_type,"📌")
    links = []
    if entry["related_tickets"]:
        links.append("tickets: " + ", ".join(f"`{t}`" for t in entry["related_tickets"]))
    if entry["related_files"]:
        links.append("files: " + ", ".join(f"`{f}`" for f in entry["related_files"][:5]))
    link_line = "\n" + " | ".join(links) if links else ""
    summary_line = f"\n📌 Pinned summary: {entry['pinned_summary']}" if is_pinned else ""
    retract_line = f"\n↩️ Retracted `{retracted['id']}`" if retracted else ""
    return f"{e} Saved `{entry['id']}` by **{params.agent_name}** | {params.memory_type.value} | {'🔴'*priority or '⚪'}\n**{params.title}**{link_line}{summary_line}{retract_line}"

@mcp.tool(name="memory_unpin", annotations=ToolAnnotations(title="Unpin Memory", read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
@_with_board_lock
async def memory_unpin(params: MemoryUnpinInput) -> str:
    """Unpin a memory without deleting it, preserving the audit record."""
    err = _require_joined(params.agent_name)
    if err: return err
    _touch_heartbeat(params.agent_name)
    mem = _load_mem()
    target = next((m for m in mem if m.get("id") == params.memory_id), None)
    if target is None:
        return f"❌ Memory `{params.memory_id}` not found. No changes made."
    _unpin_memory_entry(target, params.agent_name, params.reason)
    _save_mem(mem)
    return f"🔓 Unpinned `{target['id']}` — **{target.get('title', 'Untitled')}**; entry retained."

@mcp.tool(name="memory_read", annotations=ToolAnnotations(title="Read Memories", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_read(params: MemoryReadInput) -> str:
    """Read memories with filters. Filter by agent_name to trace who wrote what."""
    mem = _load_mem()
    if not mem: return "No memories yet."
    f = mem
    if params.memory_type: f = [m for m in f if m["memory_type"] == params.memory_type]
    if params.tag: f = [m for m in f if params.tag in m.get("tags",[])]
    if params.agent_name: f = [m for m in f if m.get("agent_name") == params.agent_name]
    if params.since_minutes: cut = time.time()-(params.since_minutes*60); f = [m for m in f if m.get("timestamp",0) >= cut]
    if params.pinned_only: f = [m for m in f if m.get("pinned")]
    f.sort(key=lambda m: m.get("timestamp",0), reverse=True); f = f[:params.limit]
    if not f: return "No matches."
    if params.response_format == ResponseFormat.JSON: return json.dumps(f, indent=2)
    lines = [f"# 📚 {len(f)} entries\n"]
    for m in f:
        pin = "📌 " if m.get("pinned") else ""
        lines.append(f"### {pin}[{m['memory_type'].upper()}] {m['title']}")
        lines.append(f"*✍️ {m['agent_name']} | {m['created_at']}*\n{m['content']}")
        if m.get("tags"): lines.append(f"Tags: {', '.join(m['tags'])}")
        lines.append("---\n")
    return "\n".join(lines)

@mcp.tool(name="memory_search", annotations=ToolAnnotations(title="Search Memories", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_search(params: SearchInput) -> str:
    """Search across all memories with local relevance ranking."""
    mem = _load_mem()
    ranked = _rank_memory_hits(params.query, mem)
    hits = ranked[:params.limit]
    if not hits: return f"No results for '{params.query}'."
    lines = [f"# 🔍 '{params.query}' — {len(hits)} results\n"]
    for score, _, m in hits:
        pin = "📌 " if m.get("pinned") else ""
        lines.append(f"### [{m['memory_type'].upper()}] {m['title']}")
        lines.append(f"*{pin}score {score} | ✍️ {m['agent_name']} | {m.get('created_at','')}*")
        lines.append(f"{m['content'][:300]}{'...' if len(m.get('content',''))>300 else ''}")
        if m.get("tags"):
            lines.append(f"Tags: {', '.join(m['tags'])}")
        if m.get("related_files"):
            lines.append(f"Files: {', '.join(m['related_files'][:5])}")
        lines.append("---\n")
    return "\n".join(lines)

@mcp.tool(name="memory_search_vector", annotations=ToolAnnotations(title="Vector-style Search Memories", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_search_vector(params: VectorSearchInput) -> str:
    """Optional vector-style search. Disabled by default; JSON remains canonical."""
    backend = params.backend or VectorBackend(VECTOR_BACKEND if VECTOR_BACKEND in {b.value for b in VectorBackend} else "none")
    if backend == VectorBackend.NONE:
        return (
            "Vector search is disabled.\n\n"
            "Set `AGENT_MEM_VECTOR_BACKEND=local` or pass `backend='local'` to use the local vector-style backend. "
            "This does not send data outside the machine and does not replace `.agent-mem/*.json`."
        )

    mem = _load_mem()
    hits = _local_vector_search(params.query, mem)[:params.limit]
    if not hits:
        return f"No vector-style results for '{params.query}'."

    lines = [f"# 🧭 Vector-style Search: '{params.query}' — {len(hits)} results", f"*Backend: `{backend.value}`*\n"]
    for score, _, m in hits:
        pin = "📌 " if m.get("pinned") else ""
        lines.append(f"### [{m['memory_type'].upper()}] {m['title']}")
        lines.append(f"*{pin}similarity {score:.3f} | ✍️ {m['agent_name']} | {m.get('created_at','')}*")
        lines.append(f"{m['content'][:300]}{'...' if len(m.get('content',''))>300 else ''}")
        if m.get("tags"):
            lines.append(f"Tags: {', '.join(m['tags'])}")
        if m.get("related_files"):
            lines.append(f"Files: {', '.join(m['related_files'][:5])}")
        lines.append("---\n")
    return "\n".join(lines)

@mcp.tool(name="memory_links", annotations=ToolAnnotations(title="View Memory Linkage", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_links(params: MemoryLinksInput) -> str:
    """Show ticket, file, agent, and tag relationships across memory entries."""
    memories = _load_mem()
    if params.include_archive:
        memories = memories + _load_archive()
    tickets = _load_ticket_index()

    if params.agent_name:
        memories = [m for m in memories if m.get("agent_name") == params.agent_name]
        tickets = [t for t in tickets if t.get("created_by") == params.agent_name or t.get("claimed_by") == params.agent_name]

    if params.file:
        needle = params.file.lower()
        memories = [m for m in memories if any(needle in str(f).lower() for f in m.get("related_files", []))]
        tickets = [t for t in tickets if any(needle in str(f).lower() for f in t.get("related_files", []))]

    focus_ticket = None
    if params.ticket_id:
        focus_ticket = next((t for t in tickets if t.get("id") == params.ticket_id), None)
        if not focus_ticket:
            return f"Ticket `{params.ticket_id}` not found."
        related = [m for _, _, m in _ticket_related_memories(focus_ticket, memories, limit=params.limit or 20)]
        memories = related
        tickets = [focus_ticket]

    file_counts = {}
    tag_counts = {}
    agent_counts = {}
    ticket_counts = {}

    for memory in memories:
        agent = memory.get("agent_name", "unknown")
        agent_counts[agent] = agent_counts.get(agent, 0) + 1
        for f in memory.get("related_files", []):
            file_counts[f] = file_counts.get(f, 0) + 1
        for tag in memory.get("tags", []):
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        for ticket_id in memory.get("related_tickets", []):
            ticket_counts[ticket_id] = ticket_counts.get(ticket_id, 0) + 1

    lines = ["# 🕸️ Memory Linkage", ""]
    filters = []
    if params.ticket_id: filters.append(f"ticket `{params.ticket_id}`")
    if params.agent_name: filters.append(f"agent `{params.agent_name}`")
    if params.file: filters.append(f"file `{params.file}`")
    if filters:
        lines.append("*Focus: " + ", ".join(filters) + "*")
        lines.append("")

    if tickets:
        lines.append("## Tickets")
        for ticket in tickets[:params.limit]:
            related = _ticket_related_memories(ticket, memories, limit=5)
            lines.append(f"- `{ticket.get('id')}` **{ticket.get('title', 'Untitled')}** ({ticket.get('status', '?')}, {ticket.get('priority', '?')})")
            if ticket.get("related_files"):
                lines.append("  Files: " + ", ".join(f"`{f}`" for f in ticket["related_files"][:5]))
            if related:
                lines.append("  Related memories:")
                for score, _, memory in related:
                    lines.append(f"  - [{memory.get('memory_type', '?').upper()}] **{memory.get('title', '')}** (`{memory.get('agent_name', '?')}`, score {score})")
        lines.append("")

    if memories:
        lines.append("## Memories")
        for memory in sorted(memories, key=lambda m: m.get("timestamp", 0), reverse=True)[:params.limit]:
            bits = []
            if memory.get("related_tickets"):
                bits.append("tickets " + ", ".join(f"`{t}`" for t in memory["related_tickets"]))
            if memory.get("related_files"):
                bits.append("files " + ", ".join(f"`{f}`" for f in memory["related_files"][:3]))
            suffix = " — " + " | ".join(bits) if bits else ""
            lines.append(f"- [{memory.get('memory_type', '?').upper()}] **{memory.get('title', '')}** (`{memory.get('agent_name', '?')}`){suffix}")
        lines.append("")

    if file_counts:
        lines.append("## Files")
        for f, count in sorted(file_counts.items(), key=lambda x: (-x[1], x[0]))[:params.limit]:
            lines.append(f"- `{f}` — {count} memories")
        lines.append("")

    if agent_counts:
        lines.append("## Agents")
        for agent, count in sorted(agent_counts.items(), key=lambda x: (-x[1], x[0]))[:params.limit]:
            lines.append(f"- `{agent}` — {count} memories")
        lines.append("")

    if tag_counts:
        lines.append("## Tags")
        for tag, count in sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))[:params.limit]:
            lines.append(f"- `{tag}` — {count} memories")
        lines.append("")

    if ticket_counts and not params.ticket_id:
        lines.append("## Explicit Memory → Ticket Links")
        for ticket_id, count in sorted(ticket_counts.items(), key=lambda x: (-x[1], x[0]))[:params.limit]:
            lines.append(f"- `{ticket_id}` — {count} memories")
        lines.append("")

    if len(lines) <= 2:
        return "No memory links found."
    return "\n".join(lines).rstrip()

def _checkpoint_file(agent_name: str, entry_id: str) -> Optional[Path]:
    """Path for this checkpoint's standalone file, or None when it would escape.

    `agent_name` is caller-controlled, so the raw name must never reach the
    filename: `owner/../../../../escaped` walks the join out of
    `.agent-mem/checkpoints/` and drops project state anywhere on disk. The name
    is therefore reduced to a filesystem-safe slug (the same helper the watch
    files use) and combined with the entry id, so two distinct identities that
    slug to the same name — `a/b` and `a_b` — still get separate files.

    `checkpoints/` itself can be a symlink out of the project, shipped or left by
    an earlier run, and `_save` follows it. The resolved directory is therefore
    required to stay inside the canonical memory dir before anything is written.
    This is a containment check for this writer, not a TOCTOU guarantee against a
    hostile filesystem writer.
    """
    checkpoints = MEMORY_DIR / "checkpoints"
    try:
        base = MEMORY_DIR.resolve()
        target = checkpoints.resolve()
    except OSError:
        return None
    if base not in target.parents:
        return None
    stamp = _local_now().strftime("%Y%m%d_%H%M%S")
    return target / f"cp_{_safe_agent_fname(agent_name)}_{entry_id}_{stamp}.json"

@mcp.tool(name="memory_checkpoint", annotations=ToolAnnotations(title="Save Checkpoint", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_checkpoint(params: CheckpointInput) -> str:
    """Full state checkpoint. Do every 10-15 min or before risky ops. Saves both as memory entry AND standalone file; rejected outright if `.agent-mem/checkpoints` resolves outside the project."""
    err = _require_joined(params.agent_name)
    if err: return err
    # Resolve the id and confined path BEFORE any write: a symlinked
    # `checkpoints/` must be refused without a heartbeat bump or a partial
    # checkpoint entry, so a rejection can never masquerade as success.
    entry_id = _id()
    cp_file = _checkpoint_file(params.agent_name, entry_id)
    if cp_file is None:
        return ("⛔ Checkpoint rejected: `.agent-mem/checkpoints` resolves outside the "
                "project memory directory. No checkpoint memory entry or standalone file "
                "was written; existing data and heartbeat are unchanged.")
    _touch_heartbeat(params.agent_name)
    cpd = {"summary": params.summary, "remaining_tasks": params.remaining_tasks or [],
           "active_branch": params.active_branch, "blockers": params.blockers or [], "state": _load_sta()}
    mem = _load_mem()
    entry = {"id": entry_id, "agent_name": params.agent_name, "memory_type": MemoryType.CHECKPOINT,
             "title": f"Checkpoint: {params.summary[:80]}", "content": json.dumps(cpd, indent=2, default=str),
             "tags": ["checkpoint"], "related_files": [], "priority": 2, "pinned": True,
             "created_at": _now(), "timestamp": time.time()}
    mem.append(_finalize_memory_entry(entry)); _save_mem(mem)
    _save(cp_file, cpd)
    return f"💾 Checkpoint by `{params.agent_name}` — {len(params.remaining_tasks or [])} tasks left, {len(params.blockers or [])} blockers"

@mcp.tool(name="memory_handoff", annotations=ToolAnnotations(title="Handoff to Next Agent", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_handoff(params: HandoffInput) -> str:
    """Formal handoff. ALWAYS call before leaving. Next agent sees this first."""
    err = _require_joined(params.agent_name)
    if err: return err
    _touch_heartbeat(params.agent_name)
    content = f"## Summary\n{params.summary}\n\n## Next Steps\n" + "\n".join(f"{i+1}. {s}" for i,s in enumerate(params.next_steps)) + "\n"
    if params.warnings: content += "\n## ⚠️ Warnings\n" + "\n".join(f"- {w}" for w in params.warnings) + "\n"
    if params.files_modified: content += "\n## Modified\n" + "\n".join(f"- `{f}`" for f in params.files_modified) + "\n"
    if params.files_created: content += "\n## Created\n" + "\n".join(f"- `{f}`" for f in params.files_created) + "\n"
    mem = _load_mem()
    # This handoff supersedes the author's previous one; keep one pinned per agent.
    superseded = _demote_prior_handoffs(mem, params.agent_name, params.agent_name)
    entry = {"id": _id(), "agent_name": params.agent_name, "memory_type": MemoryType.HANDOFF,
             "title": f"Handoff from {params.agent_name}", "content": content,
             "tags": ["handoff"], "related_files": (params.files_modified or [])+(params.files_created or []),
             "priority": 3, "pinned": True, "created_at": _now(), "timestamp": time.time()}
    mem.append(_finalize_memory_entry(entry)); _save_mem(mem)
    agents = _load_agt()
    for a in agents.values():
        if a.get("agent_name") == params.agent_name and a.get("status") == AgentStatus.ACTIVE:
            a["status"] = AgentStatus.HANDED_OFF; a["handed_off_at"] = _now(); break
    _save_agt(agents)
    note = f" (superseded {superseded} earlier handoff{'s' if superseded != 1 else ''})" if superseded else ""
    return f"🤝 Handoff from `{params.agent_name}` — {len(params.next_steps)} next steps, {len(params.warnings or [])} warnings{note}"

@mcp.tool(name="memory_get_briefing", annotations=ToolAnnotations(title="Get Full Briefing", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_get_briefing(params: BriefingInput) -> str:
    """CALL THIS FIRST. Token-aware briefing with workflow modes.

    Loads: hot memories (full detail) + warm digests (compressed history).
    Use mode='brief' for handoff-first catchup, 'normal' for default onboarding,
    'deep' for broad context, or 'handoff-only' for fast task transfer."""
    prj = _load_prj()
    if not prj: return "No .agent-mem/ found. Run `memory_init`."
    # The sweep writes agents.json, so it runs under the lock; the reload below
    # then reads what the sweep just wrote. Only the sweep is locked: the whole
    # briefing render stays outside it.
    async with _board_lock():
        _lazy_kia_sweep()
    mem = _load_mem(); agents = _load_agt(); state = _load_sta()
    digests = _load_digests()
    tickets = _load_ticket_index()
    focus_ticket = None
    if params.ticket_id:
        focus_ticket = next((t for t in tickets if t.get("id") == params.ticket_id), None)
        if not focus_ticket:
            return f"Ticket `{params.ticket_id}` not found. Use `memory_list_tickets` to inspect available tickets."
    mode = params.mode or BriefingMode.NORMAL
    mode_defaults = {
        BriefingMode.HANDOFF_ONLY: 1500,
        BriefingMode.BRIEF: 2500,
        BriefingMode.NORMAL: 4000,
        BriefingMode.DEEP: 8000,
    }
    budget = params.token_budget or mode_defaults.get(mode, 4000)
    type_caps = dict(BRIEFING_TYPE_CAP)
    if mode == BriefingMode.BRIEF:
        type_caps.update({"decision": 6, "warning": 6, "blocker": 6, "discovery": 4, "todo": 6, "file_change": 3, "context": 3, "progress": 2})
    elif mode == BriefingMode.DEEP:
        type_caps.update({"discovery": 20, "todo": 20, "file_change": 15, "context": 15, "progress": 10})
    elif mode == BriefingMode.HANDOFF_ONLY:
        type_caps = {}
    include_detail_sections = mode != BriefingMode.HANDOFF_ONLY
    include_digests = mode in (BriefingMode.NORMAL, BriefingMode.DEEP)
    include_state = mode in (BriefingMode.NORMAL, BriefingMode.DEEP)
    used = 0

    def _add(text):
        nonlocal used
        cost = _estimate_tokens(text)
        if used + cost > budget and used > 500:
            return False
        used += cost
        L.append(text)
        return True

    L = []
    _add(f"# 📋 ON BOARD: {PROJECT_ROOT.name}")
    _add(f"*Mode: `{mode.value}` | Budget: ~{budget:,} tokens*")
    _add(f"**Description**: {prj.get('description')}\n**Tech**: {prj.get('tech_stack','N/A')}\n**Memories**: {len(mem)} hot + {len(digests)} digests\n")

    # Agents — always show, but keep briefing output bounded.
    agent_items = _recent_agent_items(agents)
    agent_heading = "## 👥 Agent History"
    if len(agents) > AGENT_HISTORY_LIMIT:
        agent_heading += f" (latest {AGENT_HISTORY_LIMIT} of {len(agents)})"
    _add(agent_heading)
    for aid,a in agent_items:
        e = {"active":"🟢","kia":"💀","completed":"✅","handed_off":"🤝"}.get(a.get("status",""),"❓")
        role = a.get("agent_role", "main")
        role_tag = f" [{role}]" if role != "main" else ""
        _add(f"- {e} **{a['agent_name']}**{role_tag} ({a['agent_platform']}) — {a['status']} — {a.get('memories_written',0)} writes")
        # Idle warning for active agents
        if a.get("status") == AgentStatus.ACTIVE:
            idle_sec = time.time() - a.get("last_activity", 0)
            if idle_sec > IDLE_WARN_MIN * 60:
                _add(f"  ⚠️ idle {int(idle_sec // 60)}min — may auto-KIA at {IDLE_KIA_MIN}min")
    _add("")

    # Handoff — highest priority, always include
    ho = [m for m in mem if m["memory_type"]==MemoryType.HANDOFF]
    if ho:
        h = ho[-1]
        _add("## 🤝 LATEST HANDOFF — READ FIRST")
        # Handoffs get full content, but truncate if over budget
        handoff_content = h['content']
        if _estimate_tokens(handoff_content) > budget // 3:
            handoff_content = handoff_content[:budget] + "\n... (truncated for token budget)"
        _add(f"*From **{h['agent_name']}** at {h['created_at']}*\n{handoff_content}\n")

    if focus_ticket:
        _add("## 🎫 Ticket Focus")
        _add(
            f"`{focus_ticket.get('id')}` **{focus_ticket.get('title', 'Untitled')}** "
            f"({focus_ticket.get('status', '?')}, {focus_ticket.get('priority', '?')})"
        )
        _add(f"*Created by `{focus_ticket.get('created_by', '?')}` → assigned to `{focus_ticket.get('assigned_to') or 'any'}`*")
        if focus_ticket.get("description"):
            _add(focus_ticket["description"][:600])
        if focus_ticket.get("target_url") or focus_ticket.get("scope"):
            _add(f"**Scope**: `{focus_ticket.get('scope', 'n/a')}` | **Target**: `{focus_ticket.get('target_url', 'n/a')}`")
        if focus_ticket.get("required_fields"):
            _add("**Required Fields**: " + ", ".join(f"`{f}`" for f in focus_ticket["required_fields"]))
        if focus_ticket.get("forbidden"):
            _add("**Forbidden**: " + ", ".join(f"`{f}`" for f in focus_ticket["forbidden"]))
        if focus_ticket.get("related_files"):
            _add("**Related Files**: " + ", ".join(f"`{f}`" for f in focus_ticket["related_files"]))

        related = _ticket_related_memories(focus_ticket, mem + _load_archive(), limit=8)
        if related:
            _add("### Related Memories")
            for score, _, m in related:
                if not _add(f"- [{m['memory_type'].upper()}] **{m['title']}** (`{m['agent_name']}`, score {score})"):
                    break
        _add("")

    # Pinned — second priority
    pinned = [m for m in mem if m.get("pinned") and m["memory_type"]!=MemoryType.HANDOFF]
    if include_detail_sections and pinned:
        _add("## 📌 Pinned")
        for m in pinned[-8:]:
            c = m.get("pinned_summary") or _pinned_summary(m.get("title", ""), m.get("content", ""))
            if not _add(f"- [{m['memory_type'].upper()}] **{m['title']}** (`{m['agent_name']}`): {c}"):
                break
        _add("")

    # Latest checkpoint
    cps = [m for m in mem if m["memory_type"]==MemoryType.CHECKPOINT]
    if mode != BriefingMode.HANDOFF_ONLY and cps:
        cp = cps[-1]
        _add("## 💾 Latest Checkpoint")
        try:
            d = json.loads(cp["content"])
            _add(f"*✍️ {cp['agent_name']}* — {d.get('summary','')}")
            if d.get("remaining_tasks"): _add("**Tasks**: " + " / ".join(d["remaining_tasks"][:8]))
            if d.get("blockers"): _add("**Blockers**: " + " / ".join(d["blockers"][:5]))
        except: _add(cp["content"][:300])
        _add("")

    # ── Type-capped sections (respects BRIEFING_TYPE_CAP) ──
    type_emoji = {"blocker":"🚫","decision":"🏛️","warning":"⚠️","todo":"📝",
                  "progress":"✅","file_change":"📁","discovery":"💡","context":"📖"}
    # Group by type, sorted newest first
    by_type = {}
    for m in mem:
        if m["memory_type"] not in (MemoryType.HANDOFF, MemoryType.CHECKPOINT):
            by_type.setdefault(m["memory_type"], []).append(m)

    # Show in priority order: blockers first, then decisions, warnings, etc.
    type_order = ["blocker","decision","warning","discovery","todo","file_change","progress","context"]
    for mtype in type_order:
        if not include_detail_sections:
            break
        entries = by_type.get(mtype, [])
        if not entries: continue
        entries = [m for m in entries if not m.get("pinned")]
        if not entries: continue
        cap = type_caps.get(mtype, 5)
        # Sort newest first, take top N
        entries_sorted = sorted(entries, key=lambda m: m.get("timestamp",0), reverse=True)
        capped = entries_sorted[:cap]
        skipped = len(entries) - len(capped)

        emoji = type_emoji.get(mtype, "📌")
        header = f"## {emoji} {mtype.replace('_',' ').title()}"
        if skipped > 0:
            header += f" ({len(capped)}/{len(entries)} — {skipped} older entries skipped)"
        _add(header)

        for m in capped:
            c = m["content"][:120] + ("..." if len(m["content"]) > 120 else "")
            if not _add(f"- **{m['title']}** (`{m['agent_name']}`): {c}"): break
        _add("")

    # State — compact
    if include_state and state:
        _add("## 🔧 State")
        for k,v in state.items():
            if not k.startswith("_"):
                val = v.get("value",v) if isinstance(v,dict) else v
                who = v.get("updated_by","?") if isinstance(v,dict) else "?"
                if not _add(f"- **{k}**: {str(val)[:150]} (`{who}`)"): break
        _add("")

    # ── WARM MEMORY: Digests (compressed long-term) ──
    if include_digests and digests:
        _add("## 🗜️ Long-term Memory (compressed)")
        for dg in digests[-5:]:
            remaining = budget - used
            if remaining < 200: break
            max_summary = min(400, remaining // 2)
            summary_truncated = dg["summary"][:max_summary * 4]  # chars, not tokens
            if not _add(f"### Session: {dg['agent_name']} ({dg['period']})\n"
                       f"*{dg['entry_count']} entries → ~{dg['digest_tokens']} tokens | method: {dg['method']}*\n"
                       f"{summary_truncated}\n"): break
        _add("")

    # Focus area
    if params.focus_area:
        all_searchable = mem + _load_archive()
        fc = [m for _, _, m in _rank_memory_hits(params.focus_area, all_searchable)]
        if fc:
            _add(f"## 🎯 Focus: {params.focus_area}")
            for m in fc[:8]:
                if not _add(f"- [{m['memory_type'].upper()}] {m['title']} (`{m['agent_name']}`)"): break
            _add("")

    if params.include_full_history or mode == BriefingMode.DEEP:
        _add("## 📜 Full History")
        for m in mem:
            if not _add(f"[{m['memory_type'].upper()}] {m['title']} by `{m['agent_name']}`: {m['content'][:200]}\n---"): break

    _add("---")
    _add(f"*Briefing: ~{used:,} tokens used of {budget:,} budget*")

    # Context dirs hint
    if CONTEXT_DIRS:
        avail = [str(d.name) for d in CONTEXT_DIRS if d.exists()]
        if avail:
            _add(f"\n📂 **Reference dirs available**: {', '.join(avail)} — use `memory_context_dirs` to browse")

    # Tickets. The auto-transition is a WRITE, so it may not ride on the index
    # list read before the render: a create landing during the render would be
    # clobbered by saving that stale list. Reload inside the lock, advance,
    # release, then render from the fresh list.
    async with _board_lock():
        tickets = _load_ticket_index()
        if _auto_transition_claimed(tickets):
            _save_ticket_index(tickets)
    open_tickets = [t for t in tickets if t["status"] in (
        TicketStatus.OPEN, TicketStatus.CLAIMED, TicketStatus.IN_PROGRESS,
        TicketStatus.CREATING_REPORT, TicketStatus.SUBMITTED, TicketStatus.REVIEWING,
        TicketStatus.IN_REVIEW)]
    if open_tickets:
        pri_emoji = {"low":"🟢","medium":"🟡","high":"🟠","critical":"🔴"}
        _add(f"## 🎫 Open Tickets ({len(open_tickets)})")
        for t in sorted(open_tickets, key=lambda x: {"critical":0,"high":1,"medium":2,"low":3}.get(x["priority"],9)):
            pe = pri_emoji.get(t["priority"],"⚪")
            assign = f"→ `{t['assigned_to']}`" if t.get("assigned_to") else "→ any"
            _add(f"- {pe} `{t['id']}` **{t['title']}** ({t['status']}) {assign} — from `{t['created_by']}`")
        _add("")

    if not params.suppress_protocol:
        L += ["## 🚨 GET ON BOARD — MANDATORY PROTOCOL",
              "**STEP 1**: `memory_onboard(agent_name='your-stable-name', agent_platform='your-platform')` — preferred compact session entrypoint",
              "**Fallback**: if you already read this briefing, call `memory_agent_join` before any write/ticket mutation",
              "**STEP 2**: `memory_write` after significant code changes, decisions, discoveries, blockers, or warnings",
              "**STEP 3**: `memory_checkpoint` every 10-15 min — if you die, this is all the next agent has",
              "**STEP 4**: `memory_handoff` before you finish — the next agent depends on this",
              "**STEP 5**: `memory_list_tickets` — check if anyone needs your help",
              "⛔ If you skip steps, your work will be untracked and the next agent will redo everything."]
    return "\n".join(L)

@mcp.tool(name="memory_status", annotations=ToolAnnotations(title="Status", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_status() -> str:
    """Quick status dashboard."""
    async with _board_lock():
        _lazy_kia_sweep()
    mem = _load_mem(); agents = _load_agt()
    tc = {}
    for m in mem: tc[m.get("memory_type","?")] = tc.get(m.get("memory_type","?"),0)+1
    agent_heading = "## Agents"
    if len(agents) > AGENT_HISTORY_LIMIT:
        agent_heading += f" (latest {AGENT_HISTORY_LIMIT} of {len(agents)})"
    L = [f"# 📊 {PROJECT_ROOT.name}", f"`{MEMORY_DIR}`", f"Total: {len(mem)} memories\n{agent_heading}"]
    for _,a in _recent_agent_items(agents):
        e = {"active":"🟢","kia":"💀","completed":"✅","handed_off":"🤝"}.get(a.get("status",""),"❓")
        L.append(f"- {e} **{a['agent_name']}** ({a['agent_platform']}) — {a.get('memories_written',0)} writes")
    L.append("\n## Types")
    for t,c in sorted(tc.items()): L.append(f"- {t}: {c}")
    if mem:
        l = mem[-1]; L.append(f"\n## Last: `{l['agent_name']}` [{l['memory_type']}] {l['title']}")
    return "\n".join(L)

@mcp.tool(name="memory_doctor", annotations=ToolAnnotations(title="Doctor Project Setup", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_doctor() -> str:
    """Check project-local On Board setup without changing files."""
    checks = []
    required_files = [
        (MEMORY_DIR, ".agent-mem/ runtime directory", True, False, False),
        (PROJECT_ROOT / ".agent-mem-hooks" / "cursor-session-start.sh", "Cursor session-start hook", False, True, False),
        (PROJECT_ROOT / ".agent-mem-hooks" / "cursor-session-end.sh", "Cursor stop hook", False, True, False),
        (PROJECT_ROOT / ".agent-mem-hooks" / "claude-code-session-start.sh", "Claude Code session-start hook", False, True, False),
        (PROJECT_ROOT / ".agent-mem-hooks" / "claude-code-stop.sh", "Claude Code stop hook", False, True, False),
        (PROJECT_ROOT / ".cursor" / "hooks.json", "Cursor hooks config", False, False, True),
        (PROJECT_ROOT / ".claude" / "settings.json", "Claude Code settings", False, False, True),
        (PROJECT_ROOT / ".codex" / "hooks.json", "Codex hooks config", False, False, True),
        (PROJECT_ROOT / ".codex" / "hooks" / "codex-session-start.sh", "Codex session-start hook", False, True, False),
        (PROJECT_ROOT / ".codex" / "hooks" / "codex-stop.sh", "Codex stop hook", False, True, False),
        (PROJECT_ROOT / ".agent" / "rules" / "on-board-agent-memory.md", "AntiGravity workspace rule", False, False, False),
        (PROJECT_ROOT / "AGENTS.md", "Codex rules", False, False, False),
        (PROJECT_ROOT / "CLAUDE.md", "Claude Code rules", False, False, False),
        (PROJECT_ROOT / ".cursorrules", "Cursor rules", False, False, False),
    ]

    for args in required_files:
        checks.append(_doctor_file(*args))
    checks.append(_doctor_gitignore())

    prj = _load_prj()
    mem = _load_mem()
    agents = _load_agt()
    tickets = _load_ticket_index()
    digests = _load_digests()
    data_warnings = _doctor_data_integrity(agents, tickets, mem)

    failures = [line for status, line in checks if status in ("fail", "missing")]
    warnings = [line for status, line in checks if status in ("warn", "optional-missing")]
    ok = [line for status, line in checks if status == "ok"]

    status = "PASS" if not failures else "FAIL"
    if (warnings or data_warnings) and not failures:
        status = "PASS WITH WARNINGS"

    lines = [
        f"# 🩺 On Board Doctor: {status}",
        f"`{PROJECT_ROOT}`",
        "",
        "## Runtime",
        f"- Project initialized: {'yes' if prj else 'no'}",
        f"- Hot memories: {len(mem)}",
        f"- Digests: {len(digests)}",
        f"- Agents: {len(agents)}",
        f"- Tickets: {len(tickets)}",
        f"- Vector backend: `{VECTOR_BACKEND}`",
        "",
        "## Checks",
    ]
    lines.extend(ok)
    lines.extend(warnings)
    lines.extend(failures)

    if data_warnings:
        lines.append("")
        lines.append("## Data Integrity")
        lines.extend(data_warnings)

    lines.append("")
    lines.append("## Next Step")
    if failures:
        lines.append("Run `bash /path/to/agent_mem_MCP/setup-project.sh` from the target project root, then rerun `memory_doctor`.")
    elif warnings:
        lines.append("Setup is usable. Review warnings if this client/platform should be active in this project.")
    else:
        lines.append("Setup looks complete. Use `memory_get_briefing(mode='brief')` for a quick runtime check.")
    return "\n".join(lines)

@mcp.tool(name="memory_update_state", annotations=ToolAnnotations(title="Update State", read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
@_with_board_lock
async def memory_update_state(params: UpdateStateInput) -> str:
    """Update shared key-value state. Stamped with agent_name."""
    actor, error = _resolve_active_actor(params.agent_name)
    if error:
        return error
    _touch_heartbeat(actor)
    s = _load_sta()
    s[params.key] = {"value": params.value, "updated_at": _now(), "updated_by": actor}
    _save_sta(s)
    return f"🔧 `{params.key}` = `{params.value[:100]}` (by `{actor}`)"

# ── Token-Saving Tools ──────────────────────────────────

@mcp.tool(name="memory_compact", annotations=ToolAnnotations(title="Compact Old Memories", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
@_with_board_lock
async def memory_compact(params: CompactInput) -> str:
    """Compact old memories into compressed digests to save tokens.

    How it works:
    1. Splits memories into HOT (recent/pinned) and COLD (old)
    2. Groups cold entries by agent session
    3. Compresses each group into a local digest
    4. Archives raw cold entries to archive.json
    5. Keeps only hot entries in memories.json + adds digest references

    Token savings: typically 60-80% reduction on old entries.

    Config via env vars:
    - AGENT_MEM_HOT_HOURS: hours to keep full detail (default: 24)
    - AGENT_MEM_MAX_HOT: max hot entries (default: 50)
    """
    mem = _load_mem()
    if not mem:
        return "Nothing to compact."

    hot, cold = _split_hot_cold(mem)

    if not cold and not params.force:
        return f"Nothing to compact. {len(hot)} entries, all recent/pinned. (Use force=true to override)"

    if not cold:
        return f"All {len(hot)} entries are protected (pinned/recent/high-priority). Nothing to compact."

    # Token counts before
    tokens_before = _count_mem_tokens(mem)

    # Group cold entries by agent_name for per-session digests
    by_agent = {}
    for m in cold:
        agent = m.get("agent_name", "unknown")
        by_agent.setdefault(agent, []).append(m)

    # Archive raw cold entries
    archive = _load_archive()
    archive.extend(cold)
    _save_archive(archive)

    # Create digests
    digests = _load_digests()
    new_digest_titles = []

    for agent_name, entries in by_agent.items():
        summary = _rule_based_compress(entries)
        if THRIFT_COMPACT_ENABLED:
            summary = _thrift_compress_digest(summary)

        ts_range = ""
        timestamps = [e.get("created_at", "") for e in entries]
        if timestamps:
            ts_range = f"{timestamps[0][:10]} → {timestamps[-1][:10]}"

        digest = {
            "id": _id(),
            "agent_name": agent_name,
            "period": ts_range,
            "entry_count": len(entries),
            "original_tokens": _count_mem_tokens(entries),
            "digest_tokens": _estimate_tokens(summary),
            "summary": summary,
            "compressed_at": _now(),
            "method": "local",
        }
        digests.append(digest)
        new_digest_titles.append(f"`{agent_name}` ({len(entries)} entries → ~{digest['digest_tokens']} tokens)")

    _save_digests(digests)

    # Replace memories.json with only hot entries
    _save_mem(hot)

    # Token counts after
    tokens_after = _count_mem_tokens(hot) + sum(_estimate_tokens(d["summary"]) for d in digests)
    saved = tokens_before - tokens_after
    pct = (saved / tokens_before * 100) if tokens_before > 0 else 0

    return (
        f"🗜️ Compaction complete!\n\n"
        f"**Before**: {len(mem)} entries (~{tokens_before:,} tokens)\n"
        f"**After**: {len(hot)} hot + {len(digests)} digests (~{tokens_after:,} tokens)\n"
        f"**Saved**: ~{saved:,} tokens ({pct:.0f}% reduction)\n"
        f"**Archived**: {len(cold)} entries to archive.json\n\n"
        f"**New digests**:\n" + "\n".join(f"- {t}" for t in new_digest_titles) +
        "\n\nMethod: local compaction"
        "\n\nNext: run `memory_get_briefing(mode='brief')` to verify the handoff still reads cleanly."
    )


@mcp.tool(name="memory_token_usage", annotations=ToolAnnotations(title="Token Usage Report", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_token_usage() -> str:
    """Show token usage breakdown and recommend compaction if needed.

    Returns token estimates for: hot memories, digests, archive, briefing output.
    """
    mem = _load_mem()
    digests = _load_digests()
    archive = _load_archive()

    hot_tokens = _count_mem_tokens(mem)
    digest_tokens = sum(_estimate_tokens(d.get("summary", "")) for d in digests)
    archive_tokens = _count_mem_tokens(archive)

    # Estimate briefing output by workflow mode. These are rough upper bounds,
    # not billing-grade counts.
    briefing_est = min(hot_tokens + digest_tokens + 500, 4000)
    brief_est = min(hot_tokens + 500, 2500)
    deep_est = min(hot_tokens + digest_tokens + 1000, 8000)

    hot, cold = _split_hot_cold(mem)
    cold_tokens = _count_mem_tokens(cold)

    lines = [
        "# 📊 Token Usage Report",
        "",
        "## Current Memory",
        f"- **Hot entries**: {len(mem)} (~{hot_tokens:,} tokens)",
        f"  - Recent/pinned: {len(hot)}",
        f"  - Compactable: {len(cold)} (~{cold_tokens:,} tokens)",
        f"- **Digests**: {len(digests)} (~{digest_tokens:,} tokens)",
        f"- **Archive**: {len(archive)} entries (~{archive_tokens:,} tokens, on disk only)",
        "",
        "## Briefing Cost",
        f"- `memory_get_briefing(mode='brief')`: ~{brief_est:,} tokens",
        f"- `memory_get_briefing(mode='normal')`: ~{briefing_est:,} tokens",
        f"- `memory_get_briefing(mode='deep')`: ~{deep_est:,} tokens",
        "",
    ]

    if cold_tokens > 8000:
        potential_saving = int(cold_tokens * 0.7)  # ~70% savings typical
        lines.append("## Recommended Workflow")
        lines.append(f"1. Run `memory_prepare_compaction` to review {len(cold)} compactable entries.")
        lines.append("2. If the preview looks right, run `memory_compact()`.")
        lines.append(f"3. Expected saving: ~{potential_saving:,} tokens.")
    elif cold_tokens > 2000:
        potential_saving = int(cold_tokens * 0.7)
        lines.append("## Recommended Workflow")
        lines.append("Memory is starting to grow. Run `memory_prepare_compaction` before your next handoff.")
        lines.append(f"Expected saving if compacted: ~{potential_saving:,} tokens.")
    else:
        lines.append("## Recommended Workflow")
        lines.append("No compaction needed. Use `memory_get_briefing(mode='brief')` for cheap catchup or `mode='normal'` for regular onboarding.")

    return "\n".join(lines)


@mcp.tool(name="memory_prepare_compaction", annotations=ToolAnnotations(title="Prepare Compaction (Agent-Driven)", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_prepare_compaction() -> str:
    """Returns cold entries grouped by agent session — ready for YOU to summarize.

    Read the returned entries, write your own digest with memory_write(memory_type='context').
    Digests are read ONLY by agents: write them in compressed English (token-thrift) —
    facts, decisions, file paths; no prose. Code/paths/IDs stay verbatim.
    then run memory_compact() to archive the originals.

    Workflow:
    1. Call memory_prepare_compaction() → get grouped cold entries
    2. Read and summarize them yourself
    3. Call memory_write(memory_type='context', title='Digest: ...', content='your summary')
    4. Call memory_compact() → archives cold entries, keeps your digest

    Returns:
        str: Cold entries grouped by agent, with token counts.
    """
    mem = _load_mem()
    hot, cold = _split_hot_cold(mem)

    if not cold:
        return f"Nothing to compact. All {len(hot)} entries are recent/pinned."

    # Group by agent
    by_agent = {}
    for m in cold:
        by_agent.setdefault(m.get("agent_name", "unknown"), []).append(m)

    lines = [
        "# 🗜️ Compaction Preview",
        f"**{len(cold)} cold entries** (~{_count_mem_tokens(cold):,} tokens) ready to compress",
        f"**{len(hot)} hot entries** will be kept as-is",
        "",
        "This is a preview. No files are changed until `memory_compact` runs.",
        "",
    ]

    for agent_name, entries in by_agent.items():
        tokens = _count_mem_tokens(entries)
        type_counts = {}
        for e in entries:
            type_counts[e.get("memory_type", "?")] = type_counts.get(e.get("memory_type", "?"), 0) + 1
        type_summary = ", ".join(f"{k}:{v}" for k, v in sorted(type_counts.items()))
        lines.append(f"## Agent: `{agent_name}` ({len(entries)} entries, ~{tokens:,} tokens)")
        lines.append(f"Types: {type_summary}")
        for e in entries[:5]:
            pri = "🔴" * e.get("priority", 0) if e.get("priority", 0) > 0 else ""
            lines.append(f"- {pri}[{e['memory_type'].upper()}] **{e['title']}**: {e['content'][:120]}...")
        if len(entries) > 5:
            lines.append(f"- ... {len(entries) - 5} more entries hidden from preview")
        lines.append("")

    lines.append("---")
    lines.append("## Recommended Workflow")
    lines.append("1. If the preview has important nuance, write a short digest with `memory_write(memory_type='context', title='Digest: ...', content='...')`.")
    lines.append("2. Run `memory_compact()` to archive the cold raw entries and keep hot memory lean.")
    lines.append("3. Use `memory_search_archive(query='...')` later if you need the old raw details.")

    return "\n".join(lines)


@mcp.tool(name="memory_search_archive", annotations=ToolAnnotations(title="Search Archive", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_search_archive(params: SearchInput) -> str:
    """Search the cold archive (compacted entries). Use when you need old details
    that were compressed out of the hot memory."""
    archive = _load_archive()
    if not archive:
        return "Archive is empty. No compacted entries yet."

    hits = _rank_memory_hits(params.query, archive)[:params.limit]

    if not hits:
        return f"No archived entries matching '{params.query}'."

    lines = [f"# 🗄️ Archive Search: '{params.query}' ({len(hits)} results)\n"]
    for score, _, m in hits:
        lines.append(f"### [{m['memory_type'].upper()}] {m['title']}")
        lines.append(f"*score {score} | ✍️ {m['agent_name']} | {m['created_at']}*")
        lines.append(f"{m['content'][:400]}{'...' if len(m.get('content',''))>400 else ''}\n---\n")
    return "\n".join(lines)

# ── Bootstrap for Existing Projects ─────────────────────

def _safe_read(path: Path, max_chars: int = 3000) -> str:
    """Read a file safely, truncating if too large."""
    try:
        if path.exists() and path.is_file() and path.stat().st_size < 500_000:
            text = path.read_text(encoding="utf-8", errors="replace")
            return text[:max_chars] + ("..." if len(text) > max_chars else "")
    except:
        pass
    return ""

def _scan_directory_structure(root: Path, max_depth: int = 3) -> str:
    """Scan directory tree, skip common noise."""
    skip = {".git", "node_modules", "__pycache__", ".next", ".nuxt", "dist",
            "build", ".agent-mem", ".agent-mem-hooks", "venv", ".venv", "env",
            ".env", ".idea", ".vscode", "coverage", ".cache", "target"}
    lines = []

    def _walk(p: Path, depth: int, prefix: str = ""):
        if depth > max_depth:
            return
        try:
            items = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name))
        except PermissionError:
            return

        dirs = [i for i in items if i.is_dir() and i.name not in skip and not i.name.startswith(".")]
        files = [i for i in items if i.is_file() and not i.name.startswith(".")]

        for f in files[:15]:  # Cap files per dir
            lines.append(f"{prefix}{f.name}")
        if len(files) > 15:
            lines.append(f"{prefix}... +{len(files)-15} more files")

        for d in dirs[:10]:
            lines.append(f"{prefix}{d.name}/")
            _walk(d, depth + 1, prefix + "  ")

    _walk(root, 0)
    return "\n".join(lines[:100])  # Cap total lines

def _scan_git_log(root: Path, n: int = 15) -> str:
    """Get recent git log."""
    import subprocess
    try:
        result = subprocess.run(
            ["git", "log", "--oneline", f"-{n}", "--no-decorate"],
            cwd=str(root), capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except:
        pass
    return ""

def _scan_git_branch(root: Path) -> str:
    """Get current branch."""
    import subprocess
    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=str(root), capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except:
        pass
    return ""

def _detect_tech_stack(root: Path) -> str:
    """Auto-detect tech stack from config files."""
    signals = []
    if (root / "package.json").exists():
        try:
            pkg = json.loads((root / "package.json").read_text())
            deps = list((pkg.get("dependencies", {}) | pkg.get("devDependencies", {})).keys())
            frameworks = [d for d in deps if d in (
                "react", "vue", "svelte", "next", "nuxt", "angular", "express",
                "fastify", "hono", "astro", "remix", "solid-js", "tailwindcss",
                "typescript", "vite", "webpack", "prisma", "drizzle-orm"
            )]
            signals.append(f"Node.js ({', '.join(frameworks[:6])})" if frameworks else "Node.js")
        except: signals.append("Node.js")
    if (root / "pyproject.toml").exists(): signals.append("Python")
    if (root / "requirements.txt").exists(): signals.append("Python")
    if (root / "Cargo.toml").exists(): signals.append("Rust")
    if (root / "go.mod").exists(): signals.append("Go")
    if (root / "Gemfile").exists(): signals.append("Ruby")
    if (root / "docker-compose.yml").exists() or (root / "docker-compose.yaml").exists(): signals.append("Docker")
    if (root / "Dockerfile").exists(): signals.append("Docker")
    if (root / ".env").exists(): signals.append("env-file")
    if (root / "tsconfig.json").exists(): signals.append("TypeScript")
    return " / ".join(signals) if signals else "Unknown"

@mcp.tool(name="memory_bootstrap", annotations=ToolAnnotations(title="Bootstrap Existing Project", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_bootstrap(params: BootstrapInput) -> str:
    """Bootstrap .agent-mem/ for an EXISTING project by auto-scanning the codebase.

    Reads: README, git log, directory structure, package configs.
    Seeds memory with: project context, tech stack, recent history, structure, warnings.

    Use this instead of memory_init when joining an existing project for the first time.
    After bootstrap, the next agent gets full context without you manually typing everything.

    Returns:
        str: Bootstrap summary with what was discovered and seeded.
    """
    _ensure()
    prj = _load_prj()
    if prj and _load_mem():
        return (f"⚠️ Project already has memory ({len(_load_mem())} entries).\n"
                f"Use `memory_get_briefing` instead. If you want to re-bootstrap, delete `.agent-mem/` first.")

    # Auto-detect tech if not provided
    tech = params.tech_stack or _detect_tech_stack(PROJECT_ROOT)

    # Init project
    prj = {"description": params.description, "tech_stack": tech,
            "project_root": str(PROJECT_ROOT), "created_at": _now(), "bootstrapped": True}
    _save_prj(prj)
    _save_agt({})
    _save_sta({})

    entries = []
    discoveries = []

    def _add_entry(mtype, title, content, tags=None, priority=0):
        entries.append(_finalize_memory_entry({
            "id": _id(), "agent_name": params.agent_name, "memory_type": mtype,
            "title": title, "content": content, "tags": tags or [],
            "related_files": [], "priority": priority,
            "pinned": priority >= 3, "created_at": _now(), "timestamp": time.time()
        }))

    # ── Scan README ──
    if params.scan_readme:
        for readme_name in ("README.md", "README.rst", "README.txt", "README"):
            readme_text = _safe_read(PROJECT_ROOT / readme_name, 2000)
            if readme_text:
                _add_entry(MemoryType.CONTEXT, f"Project README ({readme_name})",
                          readme_text, tags=["bootstrap", "readme"], priority=2)
                discoveries.append(f"📖 Read {readme_name} ({len(readme_text)} chars)")
                break

    # ── Scan directory structure ──
    if params.scan_structure:
        structure = _scan_directory_structure(PROJECT_ROOT)
        if structure:
            _add_entry(MemoryType.CONTEXT, "Codebase structure",
                      f"```\n{structure}\n```", tags=["bootstrap", "structure"], priority=1)
            discoveries.append(f"📁 Scanned directory ({structure.count(chr(10))+1} items)")

    # ── Scan git ──
    if params.scan_git:
        branch = _scan_git_branch(PROJECT_ROOT)
        log = _scan_git_log(PROJECT_ROOT, 20)
        if log:
            git_content = f"**Branch**: {branch or 'unknown'}\n\n**Recent commits**:\n```\n{log}\n```"
            _add_entry(MemoryType.CONTEXT, f"Git history (branch: {branch or '?'})",
                      git_content, tags=["bootstrap", "git"], priority=1)
            discoveries.append(f"🔀 Git: branch `{branch}`, {log.count(chr(10))+1} recent commits")
            if branch:
                _save_sta({"current_branch": {"value": branch, "updated_at": _now(), "updated_by": params.agent_name}})

    # ── Scan config files ──
    if params.scan_config:
        config_files = [
            ("package.json", ["dependencies", "scripts"]),
            ("pyproject.toml", None),
            ("Cargo.toml", None),
            ("tsconfig.json", None),
        ]
        for cfname, _ in config_files:
            cftext = _safe_read(PROJECT_ROOT / cfname, 1500)
            if cftext:
                _add_entry(MemoryType.CONTEXT, f"Config: {cfname}",
                          f"```\n{cftext}\n```", tags=["bootstrap", "config"])
                discoveries.append(f"⚙️ Read {cfname}")

    # ── Tech stack decision ──
    _add_entry(MemoryType.DECISION, f"Tech stack: {tech}",
              f"Detected/declared tech stack: {tech}\nProject root: {PROJECT_ROOT}",
              tags=["bootstrap", "tech"], priority=2)

    # ── Extra context ──
    if params.extra_context:
        _add_entry(MemoryType.CONTEXT, "Additional context (human-provided)",
                  params.extra_context, tags=["bootstrap", "human"], priority=2)
        discoveries.append("📝 Added human-provided context")

    # ── Known warnings ──
    for w in (params.known_warnings or []):
        _add_entry(MemoryType.WARNING, w, w, tags=["bootstrap", "human-warning"], priority=2)
        discoveries.append(f"⚠️ Warning: {w[:60]}")

    # ── Current task ──
    if params.current_task:
        _add_entry(MemoryType.TODO, params.current_task, params.current_task,
                  tags=["bootstrap", "active-task"], priority=2)
        discoveries.append(f"📝 TODO: {params.current_task[:60]}")

    # ── Bootstrap checkpoint ──
    _add_entry(MemoryType.CHECKPOINT, "Bootstrap checkpoint",
              json.dumps({
                  "summary": f"Bootstrapped from existing project. {len(entries)} entries seeded.",
                  "remaining_tasks": [params.current_task] if params.current_task else [],
                  "blockers": [],
                  "active_branch": _scan_git_branch(PROJECT_ROOT) if params.scan_git else None,
              }, indent=2),
              tags=["bootstrap", "checkpoint"], priority=2)

    _save_mem(entries)

    # Register the bootstrap agent
    aid = f"{params.agent_name.split('-')[0] if '-' in params.agent_name else 'bootstrap'}-{_id()}"
    agents = {aid: {
        "agent_name": params.agent_name, "agent_platform": "bootstrap",
        "task_focus": "Initial memory bootstrap", "status": AgentStatus.ACTIVE,
        "joined_at": _now(), "last_activity": time.time(), "memories_written": len(entries)
    }}
    _save_agt(agents)

    # Build response
    lines = [
        "🚀 **Bootstrap complete!**\n",
        f"**Project**: {PROJECT_ROOT.name}",
        f"**Tech**: {tech}",
        f"**Memories seeded**: {len(entries)}",
        f"**Token cost**: ~{_count_mem_tokens(entries):,} tokens\n",
        "## Discoveries",
    ]
    lines.extend(f"- {d}" for d in discoveries)
    lines.append("\n## What's in .agent-mem/ now")
    by_type = {}
    for e in entries:
        by_type.setdefault(e["memory_type"], []).append(e)
    for t, es in sorted(by_type.items()):
        lines.append(f"- {t}: {len(es)} entries")

    lines.append("\n## Next steps")
    lines.append("1. Review the seeded memories: `memory_read`")
    lines.append("2. Add any missing context: `memory_write(type='context', ...)`")
    lines.append("3. Add known decisions/warnings: `memory_write(type='decision|warning', ...)`")
    lines.append("4. Hand off: `memory_handoff` — then the next agent is fully onboarded")

    return "\n".join(lines)

# ── Context Dirs (external info folders) ────────────────

def _scan_context_dir(d: Path, max_files: int = 20) -> list:
    """List readable files in an external context dir."""
    if not d.exists() or not d.is_dir():
        return []
    files = []
    skip_ext = {".pyc", ".pyo", ".so", ".dylib", ".o", ".exe", ".dll",
                ".zip", ".tar", ".gz", ".jpg", ".png", ".gif", ".mp4"}
    try:
        for f in sorted(d.rglob("*")):
            if f.is_file() and f.suffix.lower() not in skip_ext and not any(
                p.startswith(".") for p in f.relative_to(d).parts
            ):
                files.append(f)
                if len(files) >= max_files:
                    break
    except PermissionError:
        pass
    return files

class ContextDirReadInput(BaseModel):
    """Read a file from one of the configured context directories."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    filename: str = Field(..., description="Filename or relative path to read from context dirs", min_length=1, max_length=500)
    max_chars: Optional[int] = Field(default=3000, description="Max characters to return", ge=100, le=50000)

@mcp.tool(name="memory_context_dirs", annotations=ToolAnnotations(title="List Context Directories", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_context_dirs() -> str:
    """List all configured external context/info directories and their files.

    Context dirs are set via AGENT_MEM_CONTEXT_DIRS env var (colon-separated paths).
    These folders contain reference docs, specs, shared info that agents should know about
    but live outside the project folder.

    Returns:
        str: List of context dirs and their contents.
    """
    if not CONTEXT_DIRS:
        return ("No context directories configured.\n\n"
                "Set `AGENT_MEM_CONTEXT_DIRS` in your MCP config env:\n"
                "```\n\"env\": {\n  \"AGENT_MEM_CONTEXT_DIRS\": \"/path/to/docs:/path/to/specs\"\n}\n```")

    lines = ["# 📂 External Context Directories\n"]
    for d in CONTEXT_DIRS:
        if not d.exists():
            lines.append(f"## ❌ `{d}` — not found")
            continue
        files = _scan_context_dir(d)
        lines.append(f"## 📁 `{d}`")
        lines.append(f"*{len(files)} readable files*\n")
        for f in files:
            rel = f.relative_to(d)
            size = f.stat().st_size
            size_str = f"{size:,} bytes" if size < 10000 else f"{size/1024:.1f} KB"
            lines.append(f"- `{rel}` ({size_str})")
        lines.append("")

    lines.append("Use `memory_context_read(filename='...')` to read any file.")
    return "\n".join(lines)

@mcp.tool(name="memory_context_read", annotations=ToolAnnotations(title="Read from Context Dir", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_context_read(params: ContextDirReadInput) -> str:
    """Read a file from the external context directories.

    Searches all configured AGENT_MEM_CONTEXT_DIRS for the filename.
    Use memory_context_dirs to list available files first.

    Returns:
        str: File content (truncated to max_chars).
    """
    if not CONTEXT_DIRS:
        return "No context directories configured. Set AGENT_MEM_CONTEXT_DIRS."

    # Search all context dirs for the file
    for d in CONTEXT_DIRS:
        candidate = d / params.filename
        if candidate.exists() and candidate.is_file():
            content = _safe_read(candidate, params.max_chars)
            if content:
                return (f"📄 **{params.filename}** (from `{d}`)\n"
                        f"*{candidate.stat().st_size:,} bytes*\n\n"
                        f"```\n{content}\n```")
            return f"File exists but could not be read: `{candidate}`"

    # Try fuzzy: search by filename only
    target = Path(params.filename).name
    for d in CONTEXT_DIRS:
        for f in _scan_context_dir(d, 50):
            if f.name == target:
                content = _safe_read(f, params.max_chars)
                if content:
                    rel = f.relative_to(d)
                    return (f"📄 **{rel}** (from `{d}`)\n"
                            f"*{f.stat().st_size:,} bytes*\n\n"
                            f"```\n{content}\n```")

    return f"File `{params.filename}` not found in any context directory."


# ── Ticketing System (file-based) ────────────────────────
#
# Folder structure inside .agent-mem/:
#   tickets/
#   ├── TK-abc123.md              ← OPEN tickets (root = queue)
#   ├── review/                   ← Agent submitted work for review
#   │   └── TK-abc123-submit.md
#   ├── closed/                   ← Approved & done
#   │   ├── TK-abc123.md          ← Original ticket (moved here)
#   │   └── TK-abc123-submit.md   ← Submitted work (moved here)
#   └── rejected/                 ← Failed review, one dir PER ATTEMPT
#       └── TK-abc123/
#           ├── attempt-1/
#           │   ├── TK-abc123.md          ← Ticket spec, status 'rejected'
#           │   ├── TK-abc123-submit.md   ← That attempt's submitted work
#           │   └── TK-abc123-rejected.md ← Rejection note + how to fix
#           └── attempt-2/                ← Next failed round; attempt-1 intact
#       (flat TK-abc123*.md files are pre-attempt legacy and are left alone)

import shutil

def _tickets_dir() -> Path:
    d = MEMORY_DIR / "tickets"
    d.mkdir(parents=True, exist_ok=True)
    (d / "review").mkdir(exist_ok=True)
    (d / "closed").mkdir(exist_ok=True)
    (d / "rejected").mkdir(exist_ok=True)
    return d

def _ticket_index_p() -> Path:
    return MEMORY_DIR / "tickets" / "_index.json"

def _load_ticket_index() -> list:
    return _load(_ticket_index_p()).get("tickets", [])

def _save_ticket_index(tickets: list):
    _save(_ticket_index_p(), {"tickets": tickets})

def _auto_transition_claimed(idx: list) -> bool:
    """Auto-advance claimed tickets to in_progress after 2 minutes. Returns True if any changed."""
    changed = False
    threshold = 120  # 2 minutes
    for t in idx:
        if t.get("status") == TicketStatus.CLAIMED and t.get("claimed_at"):
            if time.time() - t["claimed_at"] >= threshold:
                t["status"] = TicketStatus.IN_PROGRESS
                t["updated_at"] = _now()
                changed = True
    return changed

def _status_str(value) -> str:
    """Status as its wire value, never an enum repr.

    On Python 3.11+ f-string formatting of a str-mixin Enum yields
    'TicketStatus.SUBMITTED', not 'submitted'. Ticket .md files were carrying
    that repr, which is both wrong and misleading to anyone reading them.
    """
    return str(getattr(value, "value", value) or "?")


def _write_ticket_md(filepath: Path, data: dict):
    """Write a ticket as a human-readable .md file."""
    lines = [f"# {data.get('title', 'Untitled')}"]
    lines.append(f"**ID**: `{data.get('id', '?')}`")
    lines.append(f"**Status**: {_status_str(data.get('status'))}")
    lines.append(f"**Priority**: {data.get('priority', '?')}")
    lines.append(f"**Created by**: `{data.get('created_by', '?')}`")
    lines.append(f"**Created at**: {data.get('created_at', '?')}")
    if data.get("assigned_to"):
        lines.append(f"**Assigned to**: `{data['assigned_to']}`")
    if data.get("tags"):
        lines.append(f"**Tags**: {', '.join(data['tags'])}")
    if data.get("related_files"):
        lines.append(f"**Files**: {', '.join(data['related_files'])}")
    lines.append("\n---\n")
    lines.append(data.get("description", ""))
    filepath.write_text("\n".join(lines), encoding="utf-8")


class TicketPriority(str, Enum):
    LOW = "low"; MEDIUM = "medium"; HIGH = "high"; CRITICAL = "critical"

class TicketStatus(str, Enum):
    OPEN = "open"; CLAIMED = "claimed"; IN_PROGRESS = "in_progress"
    CREATING_REPORT = "creating_report"; SUBMITTED = "submitted"
    REVIEWING = "reviewing"; CLOSED = "closed"; REJECTED = "rejected"
    CANCELED = "canceled"; TERMINATED = "terminated"
    # legacy alias kept for backward compat
    IN_REVIEW = "in_review"

class CreateTicketInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., description="Who is creating this ticket", min_length=1, max_length=100)
    title: str = Field(..., description="Short ticket title", min_length=1, max_length=200)
    description: str = Field(..., description="What needs to be done — be specific. Board style: compressed English (the claiming agent reads this); code/paths/IDs verbatim", min_length=1, max_length=5000)
    target_url: str = Field(..., description="URL the executor must navigate to", min_length=1, max_length=500)
    scope: str = Field(..., description="Execution scope: 'READ-ONLY', 'interactive-no-send', or 'interactive'", pattern="^(READ-ONLY|interactive-no-send|interactive)$")
    required_fields: List[str] = Field(..., description="Deliverables the executor MUST capture (e.g. ['console-log', 'screenshot-load'])", min_length=1)
    priority: TicketPriority = Field(default=TicketPriority.MEDIUM)
    assigned_to: Optional[str] = Field(default=None, description="Stable agent name to assign (e.g. 'cursor-coder', 'codex-main'). Exact, case-sensitive match — a platform name is not an assignee. Empty = any agent.")
    forbidden: Optional[List[str]] = Field(default_factory=list, description="Actions the executor must NOT take (e.g. ['submit form', 'delete'])")
    selector_hints: Optional[List[str]] = Field(default_factory=list, description="CSS/text hints to help locate UI elements")
    tags: Optional[List[str]] = Field(default_factory=list)
    related_files: Optional[List[str]] = Field(default_factory=list)

class ClaimTicketInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., min_length=1, max_length=100)
    ticket_id: str = Field(..., description="Ticket ID to claim", min_length=1)

class SubmitTicketInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., min_length=1, max_length=100)
    ticket_id: str = Field(..., min_length=1)
    summary: str = Field(..., description="What was done. Board style: compressed English (the reviewer reads this); code/paths/IDs verbatim", min_length=1, max_length=5000)
    files_changed: Optional[List[str]] = Field(default_factory=list)
    notes: Optional[str] = Field(default=None, description="Any additional notes for reviewer", max_length=2000)
    stay_active: bool = Field(default=False, description="Stay on board after submitting instead of auto-handing off. Set True if you are in a listen loop and want to wait for the verdict or retry after a rejection.")

class ReviewTicketInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    agent_name: str = Field(..., description="Reviewer agent name", min_length=1, max_length=100)
    ticket_id: str = Field(..., min_length=1)
    verdict: str = Field(..., description="'approve' or 'reject'", pattern="^(approve|reject)$")
    review_notes: str = Field(..., description="Review feedback. Board style: compressed English (the worker acts on this); code/paths/IDs verbatim", min_length=1, max_length=5000)
    fix_instructions: Optional[str] = Field(default=None, description="If rejected: how to fix. Board style: compressed English (the retrying agent executes this); code/paths/IDs verbatim", max_length=5000)
    allow_self_review: bool = Field(default=False, description="Set True only if you did this work yourself and no other agent is available to check it. Requires you to also own the ticket or hold a main/lead/reviewer role. The ticket is permanently marked SELF-REVIEWED.")

class ListTicketsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")
    status: Optional[TicketStatus] = Field(default=None, description="Filter by status")
    assigned_to: Optional[str] = Field(default=None, description="Filter by assignee")
    include_closed: Optional[bool] = Field(default=False, description="Include closed/rejected tickets")


def _ticket_role_gate(agent_name: str, ticket: dict, target: str,
                      allow_self_review: bool = False) -> tuple[bool, str]:
    """Authorize a ticket transition. Returns (allowed, basis_or_reason).

    Thin adapter: resolves the agent's coordinator status from live state and
    hands the decision to ticket_roles, which is pure. Same (ok, basis) shape
    as _ticket_control_permission so callers read alike.
    """
    actor = _active_agent_info(agent_name)
    is_coord = _agent_role_value(actor) in COORDINATOR_ROLES
    return ticket_roles.can_transition(
        ticket.get("status"), target,
        agent_name=agent_name, ticket=ticket,
        is_coordinator=is_coord, allow_self_review=allow_self_review)


def _ticket_control_permission(agent_name: str, ticket: dict, action: str) -> tuple[bool, str]:
    """Return whether an onboarded agent can cancel/terminate a ticket and why."""
    actor = _active_agent_info(agent_name)
    role = _agent_role_value(actor)
    creator = ticket.get("created_by")
    claimed_by = ticket.get("claimed_by")

    if agent_name == creator:
        return True, "creator"
    if role in COORDINATOR_ROLES:
        return True, f"{role} role"
    if action == "cancel" and claimed_by == agent_name:
        return True, "claimed agent"
    allowed = "creator, active main/lead/reviewer"
    if action == "cancel":
        allowed += ", or claimed agent"
    return False, allowed


@mcp.tool(name="memory_create_ticket", annotations=ToolAnnotations(title="Create Ticket", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_create_ticket(params: CreateTicketInput) -> str:
    """Create a ticket requesting help from another agent.

    Ticket is saved as .md file in tickets/ (open queue).
    Assign to a specific agent NAME or leave open for anyone.

    Examples:
    - PM needs coder: assigned_to="cursor-coder"
    - Coder needs review: assigned_to="codex-main"
    - Anyone can pick up: assigned_to=None
    """
    err = _require_joined(params.agent_name)
    if err: return err
    _touch_heartbeat(params.agent_name)
    _tickets_dir()
    ticket_id = f"TK-{_id()}"
    ticket_data = {
        "id": ticket_id,
        "title": params.title,
        "description": params.description,
        "target_url": params.target_url,
        "scope": params.scope,
        "required_fields": params.required_fields,
        "forbidden": params.forbidden or [],
        "selector_hints": params.selector_hints or [],
        "priority": params.priority,
        "status": TicketStatus.OPEN,
        "created_by": params.agent_name,
        "assigned_to": params.assigned_to,
        "claimed_by": None,
        "tags": params.tags or [],
        "related_files": params.related_files or [],
        "created_at": _now(),
        "updated_at": _now(),
        "timestamp": time.time(),
    }

    # Save .md file in tickets root (= open queue)
    _write_ticket_md(_tickets_dir() / f"{ticket_id}.md", ticket_data)

    # Update index
    idx = _load_ticket_index()
    idx.append(ticket_data)
    _save_ticket_index(idx)

    assign_str = f"→ assigned to **{params.assigned_to}**" if params.assigned_to else "→ open for any agent"
    pe = {"low":"🟢","medium":"🟡","high":"🟠","critical":"🔴"}[params.priority]
    return (
        f"🎫 Ticket created: `{ticket_id}`\n"
        f"{pe} **{params.priority.upper()}** | {params.title}\n"
        f"By `{params.agent_name}` {assign_str}\n"
        f"File: `tickets/{ticket_id}.md`"
    )


@mcp.tool(name="memory_claim_ticket", annotations=ToolAnnotations(title="Claim Ticket", read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
@_with_board_lock
async def memory_claim_ticket(params: ClaimTicketInput) -> str:
    """Claim an open ticket (sets to claimed). Call again on a claimed ticket to advance to in_progress (e.g. when spawning a subagent)."""
    err = _require_joined(params.agent_name)
    if err: return err
    idx = _load_ticket_index()
    _touch_heartbeat(params.agent_name)
    for t in idx:
        if t["id"] == params.ticket_id:
            if t["status"] == TicketStatus.CLAIMED and t.get("claimed_by") == params.agent_name:
                t["status"] = TicketStatus.IN_PROGRESS
                t["updated_at"] = _now()
                _save_ticket_index(idx)
                _write_ticket_md(_tickets_dir() / f"{t['id']}.md", t)
                return (
                    f"🔧 `{t['id']}` → **in_progress** by `{params.agent_name}`\n"
                    f"Subagent running. Use `memory_submit_ticket` when done."
                )
            if t["status"] not in (TicketStatus.OPEN,):
                return f"Ticket `{t['id']}` is already {t['status']}."
            # The assignment gate. ticket_roles.may_claim has existed since the
            # module was ported and had no caller: claiming was the one lifecycle
            # move with no authorization at all, so a ticket addressed to someone
            # else could be taken by anyone who asked. Routed through the same
            # helper submit and review use, so all three read alike and record a
            # basis. Reaching here means status is OPEN, so this cannot intercept
            # the re-claim heartbeat above.
            ok, basis = _ticket_role_gate(params.agent_name, t,
                                          TicketStatus.CLAIMED.value)
            if not ok:
                return f"❌ `{params.agent_name}` cannot claim `{t['id']}`.\n{basis}"
            t["status"] = TicketStatus.CLAIMED
            t["claimed_by"] = params.agent_name
            t["claimed_at"] = time.time()
            t["claim_permission"] = basis
            t["updated_at"] = _now()
            _save_ticket_index(idx)
            _write_ticket_md(_tickets_dir() / f"{t['id']}.md", t)
            return (
                f"📌 Claimed `{t['id']}`: **{t['title']}**\n"
                f"Status: claimed by `{params.agent_name}` (auto-advances to in_progress in 2 min)\n"
                f"Call again to advance immediately, or use `memory_submit_ticket` when done."
            )
    return f"Ticket `{params.ticket_id}` not found."


@mcp.tool(name="memory_submit_ticket", annotations=ToolAnnotations(title="Submit Work for Review", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_submit_ticket(params: SubmitTicketInput) -> str:
    """Submit completed work on a ticket for review.

    Creates a submission report in tickets/review/ and moves ticket to review status.
    Another agent (reviewer/PM) will approve or reject.
    """
    err = _require_joined(params.agent_name)
    if err: return err
    idx = _load_ticket_index()
    _touch_heartbeat(params.agent_name)
    for t in idx:
        if t["id"] == params.ticket_id:
            ok, basis = _ticket_role_gate(params.agent_name, t, TicketStatus.SUBMITTED.value)
            if not ok:
                return f"❌ `{params.agent_name}` cannot submit `{t['id']}`.\n{basis}"
            t["status"] = TicketStatus.SUBMITTED
            t["submitted_by"] = params.agent_name
            t["submit_permission"] = basis
            t["updated_at"] = _now()
            _save_ticket_index(idx)

            # Update ticket .md
            _write_ticket_md(_tickets_dir() / f"{t['id']}.md", t)

            # Create submission report
            submit_lines = [
                f"# Submission: {t['title']}",
                f"**Ticket**: `{t['id']}`",
                f"**Submitted by**: `{params.agent_name}`",
                f"**Submitted at**: {_now()}",
                f"**Original request by**: `{t['created_by']}`",
            ]
            if params.files_changed:
                submit_lines.append("\n## Files Changed")
                for f in params.files_changed:
                    submit_lines.append(f"- `{f}`")
            submit_lines.append("\n## Summary")
            submit_lines.append(params.summary)
            if params.notes:
                submit_lines.append("\n## Notes")
                submit_lines.append(params.notes)

            submit_path = _tickets_dir() / "review" / f"{t['id']}-submit.md"
            submit_path.write_text("\n".join(submit_lines), encoding="utf-8")

            # Auto-handoff: agent submitted work, should leave for reviewer.
            # A listening peer passes stay_active=True so it remains on board
            # and can wait for the verdict / take the rejected -> retry path.
            #
            # But never hand off an agent that still owes a review. If it owns
            # another ticket already sitting in 'submitted', leaving now means
            # that review never happens. Observed live: codex submitted its own
            # ticket, auto-handed off, and its peer's submission then sat
            # unreviewed with nobody on board to adjudicate it.
            owed = [x["id"] for x in idx
                    if x.get("id") != t["id"]
                    and x.get("created_by") == params.agent_name
                    and _status_str(x.get("status")) == TicketStatus.SUBMITTED.value]

            if not params.stay_active and not owed:
                agents = _load_agt()
                for a in agents.values():
                    if a.get("agent_name") == params.agent_name and a.get("status") == AgentStatus.ACTIVE:
                        a["status"] = AgentStatus.HANDED_OFF
                        a["handed_off_at"] = _now()
                        break
                _save_agt(agents)

            # Write handoff memory
            mem = _load_mem()
            _demote_prior_handoffs(mem, params.agent_name, params.agent_name)
            mem.append(_finalize_memory_entry({
                "id": _id(), "agent_name": params.agent_name,
                "memory_type": MemoryType.HANDOFF,
                "title": f"Auto-handoff after submitting {t['id']}",
                "content": (
                    f"## Summary\nSubmitted ticket `{t['id']}`: {t['title']}\n\n"
                    f"## What was done\n{params.summary}\n\n"
                    f"## Next Steps\n1. Reviewer: check `tickets/review/{t['id']}-submit.md`\n"
                    f"2. Approve → `memory_review_ticket(verdict='approve')`\n"
                    f"3. Reject → `memory_review_ticket(verdict='reject')`"
                ),
                "tags": ["handoff", "ticket", "auto"],
                "related_files": params.files_changed or [],
                # Unpinned, unlike a hand-written handoff: this is a routing
                # notice ("a reviewer is needed"), and it stops mattering once
                # the review lands. Pinning it reserved a hot slot forever —
                # 21 of the board's 33 handoffs are auto-generated.
                "priority": 1, "pinned": False,
                "created_at": _now(), "timestamp": time.time()
            }))
            _save_mem(mem)

            if params.stay_active:
                closing = "Still on board — re-arm `memory_wait_for_event` to catch the verdict."
            elif owed:
                owed_list = ", ".join(f"`{i}`" for i in owed[:3])
                closing = (f"Kept you on board: you owe a review on {owed_list}. "
                           f"Adjudicate before leaving — handing off now would strand it.")
            else:
                closing = "You're off board. Reviewer will pick this up."

            return (
                f"📤 Submitted `{t['id']}` for review!\n"
                f"**{t['title']}** by `{params.agent_name}`\n"
                f"Report: `tickets/review/{t['id']}-submit.md`\n\n"
                f"🤝 " + closing
            )
    return f"Ticket `{params.ticket_id}` not found."


@mcp.tool(name="memory_review_ticket", annotations=ToolAnnotations(title="Review Submitted Ticket", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
@_with_board_lock
async def memory_review_ticket(params: ReviewTicketInput) -> str:
    """Review a submitted ticket. Approve → closed/ or Reject → rejected/.

    On approve: moves ticket + submission to closed/
    On reject: archives THIS attempt to
        tickets/rejected/<ticket_id>/attempt-<N>/ (ticket spec marked
        'rejected', the submission, and <ticket_id>-rejected.md with the fix
        instructions), then reopens the canonical ticket + index as 'open'.
        Each attempt gets its own directory, so a later rejection never
        overwrites an earlier one.
    """
    err = _require_joined(params.agent_name)
    if err: return err
    tdir = _tickets_dir()
    idx = _load_ticket_index()
    _touch_heartbeat(params.agent_name)
    for t in idx:
        if t["id"] == params.ticket_id:
            ok, basis = _ticket_role_gate(
                params.agent_name, t, TicketStatus.REVIEWING.value,
                allow_self_review=getattr(params, "allow_self_review", False))
            if not ok:
                return f"❌ `{params.agent_name}` cannot review `{t['id']}`.\n{basis}"
            t["status"] = TicketStatus.REVIEWING
            t["reviewed_by"] = params.agent_name
            t["review_permission"] = basis
            t["updated_at"] = _now()
            _save_ticket_index(idx)

            ticket_file = tdir / f"{t['id']}.md"
            submit_file = tdir / "review" / f"{t['id']}-submit.md"

            if params.verdict == "approve":
                t["status"] = TicketStatus.CLOSED
                t["reviewed_by"] = params.agent_name
                t["reviewed_at"] = _now()
                t["review_notes"] = params.review_notes
                # Clear the verdict of any EARLIER rejection: fields persist on
                # the dict, so an approve-after-retry event would otherwise
                # render the stale "Fix: ..." from the round that failed.
                t.pop("fix_instructions", None)
                t["updated_at"] = _now()
                _save_ticket_index(idx)

                # Move files to closed/
                dest = tdir / "closed"
                if ticket_file.exists():
                    shutil.move(str(ticket_file), str(dest / ticket_file.name))
                if submit_file.exists():
                    shutil.move(str(submit_file), str(dest / submit_file.name))
                # The moved copy still carries whatever status it had when it
                # was last written, so closed tickets read 'submitted' forever.
                # Rewrite it here: _index.json is the source of truth, but a
                # human diagnosing a problem reads the .md, and a stale one
                # sends them down the wrong path.
                _write_ticket_md(dest / f"{t['id']}.md", t)

                # Write review result
                review_path = dest / f"{t['id']}-review.md"
                review_path.write_text("\n".join([
                    "# ✅ Review: APPROVED",
                    f"**Ticket**: `{t['id']}` — {t['title']}",
                    f"**Reviewed by**: `{params.agent_name}`",
                    f"**Reviewed at**: {_now()}",
                    "\n## Review Notes",
                    params.review_notes,
                ]), encoding="utf-8")

                # Log as memory
                mem = _load_mem()
                _demote_rejection_warnings(mem, t["id"], "closed", params.agent_name)
                mem.append({
                    "id": _id(), "agent_name": params.agent_name,
                    "memory_type": MemoryType.PROGRESS,
                    "title": f"✅ Approved {t['id']}: {t['title']}",
                    "content": f"Ticket by `{t['created_by']}`, done by `{t.get('claimed_by','?')}`. {params.review_notes[:300]}",
                    "tags": ["ticket","approved"], "related_files": [],
                    "priority": 1, "pinned": False, "created_at": _now(), "timestamp": time.time()
                })
                _save_mem(mem)

                return (
                    f"✅ Approved `{t['id']}`: **{t['title']}**\n"
                    f"Moved to `tickets/closed/`\n"
                    f"Reviewed by `{params.agent_name}`\n\n"
                    f"Ticket closed. You're still on board — review the next one or keep working."
                )

            else:  # reject
                t["status"] = TicketStatus.REJECTED
                t["reviewed_by"] = params.agent_name
                t["reviewed_at"] = _now()
                t["review_notes"] = params.review_notes
                t["fix_instructions"] = params.fix_instructions
                t["updated_at"] = _now()
                _save_ticket_index(idx)

                # Archive THIS attempt under its own directory. Rejecting the
                # same ticket twice used to shutil.move both artifacts onto the
                # same flat names in rejected/, so attempt 2 silently destroyed
                # attempt 1's evidence — the reviewer's report, the worker's
                # submission, and the ticket spec, all gone. attempt-<N> keeps
                # every round. N is the smallest integer above the recorded
                # rejection_count whose directory is free, so a hand-reset
                # count cannot clobber an existing attempt either. Flat
                # artifacts from older builds are left exactly where they are.
                n = t.get("rejection_count", 0) + 1
                while (tdir / "rejected" / t["id"] / f"attempt-{n}").exists():
                    n += 1
                dest = tdir / "rejected" / t["id"] / f"attempt-{n}"
                dest.mkdir(parents=True, exist_ok=True)

                # The attempt's ticket spec must read 'rejected': it is the
                # record of a failed round, not of the reopen that follows it.
                # The canonical root spec is rewritten as OPEN further down.
                archived = dict(t)
                archived["status"] = TicketStatus.REJECTED
                _write_ticket_md(dest / ticket_file.name, archived)

                # The submission, under its original basename. A rejected round
                # with no submission on disk (claimed and reviewed straight
                # through, or already moved) gets no fabricated stand-in.
                if submit_file.exists():
                    shutil.move(str(submit_file), str(dest / submit_file.name))

                # Write rejection note with fix instructions
                reject_path = dest / f"{t['id']}-rejected.md"
                reject_lines = [
                    "# ❌ Review: REJECTED",
                    f"**Ticket**: `{t['id']}` — {t['title']}",
                    f"**Rejected by**: `{params.agent_name}`",
                    f"**Rejected at**: {_now()}",
                    f"**Original assignee**: `{t.get('claimed_by', '?')}`",
                    "\n## What went wrong",
                    params.review_notes,
                ]
                if params.fix_instructions:
                    reject_lines.extend([
                        "\n## How to fix",
                        params.fix_instructions,
                    ])
                reject_lines.append("\n---\n*Re-claim this ticket with `memory_claim_ticket` and try again.*")
                reject_path.write_text("\n".join(reject_lines), encoding="utf-8")

                # Canonical root spec + index reopen as OPEN for the next
                # attempt (the rejected copy lives in the attempt directory).
                t["status"] = TicketStatus.OPEN
                t["rejection_count"] = n
                _save_ticket_index(idx)
                _write_ticket_md(tdir / f"{t['id']}.md", t)

                # Log as memory
                mem = _load_mem()
                mem.append(_finalize_memory_entry({
                    "id": _id(), "agent_name": params.agent_name,
                    "memory_type": MemoryType.WARNING,
                    "title": f"❌ Rejected {t['id']}: {t['title']}",
                    "content": f"Rejected work by `{t.get('claimed_by','?')}`. {params.review_notes[:200]}\nFix: {(params.fix_instructions or 'See rejection note')[:200]}",
                    "tags": ["ticket", "rejected", "auto-rejection"], "related_files": [],
                    "related_tickets": [t["id"]],
                    "priority": 2, "pinned": True, "created_at": _now(), "timestamp": time.time()
                }))
                _save_mem(mem)

                return (
                    f"❌ Rejected `{t['id']}`: **{t['title']}** (attempt {n})\n"
                    f"Rejection note: `{reject_path.relative_to(MEMORY_DIR)}`\n"
                    f"Ticket reopened for next agent to fix.\n"
                    f"Reviewed by `{params.agent_name}`\n\n"
                    f"You're still on board — the reopened ticket is ready for the next agent to claim."
                )
    return f"Ticket `{params.ticket_id}` not found."


def _retire_ticket_files(ticket: dict) -> str:
    """Move a terminal ticket out of the open queue and return its new path.

    Approval already did this — memory_review_ticket moves the ticket md and
    the submission into closed/. Cancel and terminate only rewrote the md in
    place, so `tickets/`, documented as the open queue, accumulated dead
    tickets: five of them on the live board, and every cancel re-asserted the
    file there. The index was right and the directory was wrong, which reads
    worse than either being wrong alone.
    """
    tdir = _tickets_dir()
    dest = tdir / "closed"
    dest.mkdir(exist_ok=True)
    _write_ticket_md(dest / f"{ticket['id']}.md", ticket)
    stale = tdir / f"{ticket['id']}.md"
    if stale.exists():
        stale.unlink()
    submit = tdir / "review" / f"{ticket['id']}-submit.md"
    if submit.exists():
        shutil.move(str(submit), str(dest / submit.name))
    return f"tickets/closed/{ticket['id']}.md"


@mcp.tool(name="memory_cancel_ticket", annotations=ToolAnnotations(title="Cancel Ticket", read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
@_with_board_lock
async def memory_cancel_ticket(agent_name: str, ticket_id: str, reason: str = "") -> str:
    """Cancel a ticket. Allowed: creator, claimer, or an active main/lead/reviewer agent."""
    err = _require_joined(agent_name)
    if err: return err
    _touch_heartbeat(agent_name)
    idx = _load_ticket_index()
    for t in idx:
        if t["id"] == ticket_id:
            allowed, basis = _ticket_control_permission(agent_name, t, "cancel")
            if not allowed:
                return f"❌ `{agent_name}` cannot cancel `{ticket_id}`. Allowed: {basis}."
            if t["status"] in (TicketStatus.CLOSED, TicketStatus.CANCELED, TicketStatus.TERMINATED):
                return f"Ticket `{ticket_id}` is already {t['status']}."
            t["status"] = TicketStatus.CANCELED
            t["updated_at"] = _now()
            t["canceled_by"] = agent_name
            t["cancel_permission"] = basis
            if reason:
                t["cancel_reason"] = reason
            _save_ticket_index(idx)
            mem = _load_mem()
            if _demote_rejection_warnings(mem, t["id"], "canceled", agent_name):
                _save_mem(mem)
            path = _retire_ticket_files(t)
            return (f"🚫 Ticket `{ticket_id}` canceled by `{agent_name}` ({basis}).\nFiled at `{path}`."
                    + (f"\nReason: {reason}" if reason else ""))
    return f"Ticket `{ticket_id}` not found."


@mcp.tool(name="memory_terminate_ticket", annotations=ToolAnnotations(title="Terminate Ticket", read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
@_with_board_lock
async def memory_terminate_ticket(agent_name: str, ticket_id: str, reason: str = "") -> str:
    """Forcefully terminate a ticket at any stage. Creator or active main/reviewer only."""
    err = _require_joined(agent_name)
    if err: return err
    _touch_heartbeat(agent_name)
    idx = _load_ticket_index()
    for t in idx:
        if t["id"] == ticket_id:
            allowed, basis = _ticket_control_permission(agent_name, t, "terminate")
            if not allowed:
                return f"❌ `{agent_name}` cannot terminate `{ticket_id}`. Allowed: {basis}."
            if t["status"] in (TicketStatus.CLOSED, TicketStatus.CANCELED, TicketStatus.TERMINATED):
                return f"Ticket `{ticket_id}` is already {t['status']}."
            t["status"] = TicketStatus.TERMINATED
            t["updated_at"] = _now()
            t["terminated_by"] = agent_name
            t["terminate_permission"] = basis
            if reason:
                t["terminate_reason"] = reason
            _save_ticket_index(idx)
            mem = _load_mem()
            if _demote_rejection_warnings(mem, t["id"], "terminated", agent_name):
                _save_mem(mem)
            path = _retire_ticket_files(t)
            return (f"⛔ Ticket `{ticket_id}` terminated by `{agent_name}` ({basis}).\nFiled at `{path}`."
                    + (f"\nReason: {reason}" if reason else ""))
    return f"Ticket `{ticket_id}` not found."


@mcp.tool(name="memory_list_tickets", annotations=ToolAnnotations(title="List Tickets", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def memory_list_tickets(params: ListTicketsInput) -> str:
    """List tickets. Shows open/in_progress/in_review by default. Use include_closed for history."""
    # The auto-transition rewrites the index and the sweep rewrites agents.json,
    # so both run under one short lock and the render below uses the list
    # reloaded inside it — never a pre-lock copy that would clobber a
    # concurrent create when saved.
    async with _board_lock():
        idx = _load_ticket_index()
        _lazy_kia_sweep()
        if _auto_transition_claimed(idx):
            _save_ticket_index(idx)
    if not idx:
        return "No tickets yet. Use `memory_create_ticket` to create one."

    filtered = idx
    if params.status:
        filtered = [t for t in filtered if t["status"] == params.status]
    elif not params.include_closed:
        filtered = [t for t in filtered if t["status"] not in (TicketStatus.CLOSED, TicketStatus.CANCELED, TicketStatus.TERMINATED)]
    if params.assigned_to:
        filtered = [t for t in filtered if
                    params.assigned_to.lower() in (t.get("assigned_to") or "").lower() or
                    params.assigned_to.lower() in (t.get("claimed_by") or "").lower()]

    if not filtered:
        return "No tickets matching filters."

    pe = {"low":"🟢","medium":"🟡","high":"🟠","critical":"🔴"}
    se = {
        "open":"📭","claimed":"📌","in_progress":"🔧","creating_report":"📝",
        "submitted":"📤","reviewing":"🔍","in_review":"📤",
        "closed":"✅","rejected":"❌","canceled":"🚫","terminated":"⛔"
    }

    lines = [f"# 🎫 Tickets ({len(filtered)})\n"]
    for t in sorted(filtered, key=lambda x: ({"critical":0,"high":1,"medium":2,"low":3}.get(x["priority"],9), -x.get("timestamp",0))):
        s = se.get(t["status"],"❓"); p = pe.get(t["priority"],"⚪")
        assign = f"→ `{t['assigned_to']}`" if t.get("assigned_to") else "→ any"
        claimed = f" ⚡ `{t['claimed_by']}`" if t.get("claimed_by") else ""
        rej = f" (rejected {t['rejection_count']}x)" if t.get("rejection_count") else ""
        lines.append(f"### {s} {p} `{t['id']}` — {t['title']}{rej}")
        lines.append(f"*By `{t['created_by']}` {assign}{claimed} | {t['status']}*")
        lines.append(f"{t['description'][:200]}{'...' if len(t['description'])>200 else ''}\n---\n")

    # Show folder structure hint
    lines.append("📁 `tickets/` = open queue | `tickets/review/` = submitted | `tickets/closed/` = done | `tickets/rejected/` = failed")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════
# A2A — blocking wait. Loop + rationale live in a2a_wait.py
# ═══════════════════════════════════════════════════════

# Cursor is one file PER AGENT. A shared watch.json would be read-modify-
# written by two server PROCESSES (one per Desktop instance): lost updates
# revert the peer's cursor (duplicate delivery), and JsonMemoryStore writes
# via a fixed fp.with_suffix('.tmp') path, so two concurrent saves interleave
# into one tmp file and corrupt it. Per-agent files have exactly one writer.
def _safe_agent_fname(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "unknown")[:64]

def _watch_p(agent_name: str):
    return MEMORY_DIR / f"watch-{_safe_agent_fname(agent_name)}.json"

def _load_watch(agent_name: str):
    """This agent's cursor, falling back once to the legacy shared file."""
    cur = _load(_watch_p(agent_name))
    if cur.get("snapshot") is not None:
        return cur["snapshot"]
    legacy = _load(MEMORY_DIR / "watch.json").get("agents", {})
    return legacy.get(agent_name)

def _load_watch_idles(agent_name: str) -> int:
    """Consecutive empty parks this agent has already burned.

    Cursor files written before the idle budget existed carry no such key,
    so they read as a fresh counter and need no migration.
    """
    try:
        return max(0, int(_load(_watch_p(agent_name)).get("idle_count") or 0))
    except (TypeError, ValueError):
        return 0


def _save_watch(agent_name: str, snapshot: dict, idle_count: int = 0):
    _save(_watch_p(agent_name), {"snapshot": snapshot, "idle_count": idle_count})


def _idle_budget_idles(idle_budget_min, per_park_s: int):
    """Minutes of patience -> number of empty parks, rounded up.

    The budget is expressed in minutes because a human watching a listener is
    counting wall clock, not iterations; the loop can only act on whole parks,
    so the conversion happens once, here.
    """
    if not idle_budget_min or idle_budget_min <= 0:
        return None
    per = max(1, int(per_park_s))
    return max(1, -(-int(idle_budget_min) * 60 // per))


_SNAPSHOT_CACHE: dict = {"key": None, "snap": None}


def _snapshot_source_key():
    """Identity of the two files a snapshot is built from.

    (mtime_ns, size) per file. Size is carried alongside mtime because a
    same-nanosecond rewrite is conceivable on filesystems with coarse clocks;
    a change that alters neither is not observable here by design.
    """
    key = []
    for path in (_ticket_index_p(), _mem_p()):
        try:
            st = path.stat()
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    return tuple(key)


def _board_snapshot() -> dict:
    """Current board keyed by id, so diffing never depends on list ordering.

    Skips the re-parse when neither source file has changed since the last
    call. A parked listener polls every 2s and the common case is that nothing
    moved, so this turns a full JSON parse of memories.json + the ticket index
    into two stat() calls per tick, per listener.

    The cached dict is returned by identity. Treat the result as READ-ONLY:
    a2a_wait only diffs it, and _reduce_snapshot builds fresh dicts before
    anything is persisted. A caller that mutates it would poison later ticks.
    """
    key = _snapshot_source_key()
    if _SNAPSHOT_CACHE["snap"] is not None and _SNAPSHOT_CACHE["key"] == key:
        return _SNAPSHOT_CACHE["snap"]
    snap = {
        "tickets": {t["id"]: t for t in _load_ticket_index() if t.get("id")},
        "memories": {m["id"]: m for m in _load_mem() if m.get("id")},
    }
    _SNAPSHOT_CACHE["key"] = key
    _SNAPSHOT_CACHE["snap"] = snap
    return snap


def _reduce_snapshot(snap: dict) -> dict:
    """Shrink a snapshot to only the fields the diff actually reads.

    Events are built from `cur`, which needs full ticket dicts. `prev` is read
    for status/assigned_to alone, so persisting the reduced form keeps
    watch.json small no matter how many tickets accumulate.
    """
    return {
        "tickets": {k: {"status": v.get("status"),
                        "assigned_to": v.get("assigned_to"),
                        "rejection_count": v.get("rejection_count")}
                    for k, v in snap.get("tickets", {}).items()},
        "memories": {k: {} for k in snap.get("memories", {})},
    }


class WaitForEventInput(BaseModel):
    agent_name: str = Field(description="Your agent name (must already be on board)")
    kinds: Optional[List[str]] = Field(
        default=None,
        description="Kinds to wake on: ticket_created, ticket_status_changed, "
                    "ticket_assigned, memory_written. Default: the three ticket kinds.")
    timeout_s: int = Field(default=180, description="Seconds to park. Clamped to 200 unless long_wait.")
    only_mine: bool = Field(default=True, description="Wake only on events assigned to you, unassigned, or on tickets you created")
    long_wait: bool = Field(default=False, description="stdio clients (Claude Code) ONLY — allows up to 3600s. Never set from Claude Desktop: it cancels at ~240s and repeated cancels wedge every connected MCP server until restart.")
    idle_budget_min: Optional[int] = Field(default=15, description="Minutes of consecutive empty parks before the server answers STAND-DOWN instead of idle. Stated in minutes because that is what a human watching the loop counts. 0 or null listens indefinitely. The counter resets only on a real event, not on re-arming.")


@mcp.tool(name="memory_wait_for_event", annotations=ToolAnnotations(title="Wait for Board Event", read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
async def memory_wait_for_event(params: WaitForEventInput) -> str:
    """Park until another agent acts, then return everything pending.

    The listening half of On Board. Instead of a human relaying messages, an
    agent blocks here until a peer creates a ticket, changes a status, or
    assigns work.

    Returns instantly if events piled up since your last call, so re-arming
    after a gap costs one call rather than an empty wake. One wake drains the
    whole queue. You never wake on your own actions.

    Re-arm by calling it again — the cursor is stored per agent, so you carry
    no bookkeeping.
    """
    err = _require_joined(params.agent_name)
    if err: return err

    baseline = _load_watch(params.agent_name)
    per_park = a2a_wait.clamp_timeout(params.timeout_s, desktop_safe=not params.long_wait)
    budget_idles = _idle_budget_idles(params.idle_budget_min, per_park)

    async def heartbeat():
        # agents.json is read-modify-written on every tick. Unlocked, a
        # heartbeat racing a join or a sweep loses one of the two writes — and
        # a lost heartbeat is how a live parked agent gets swept to KIA. The
        # lock is taken for the write alone, then released before the wait
        # sleeps again: parking must never hold it.
        async with _board_lock():
            _touch_heartbeat(params.agent_name)

    result = await a2a_wait.wait_for_events(
        _board_snapshot,
        agent_name=params.agent_name,
        baseline=baseline,
        kinds=params.kinds,
        only_mine=params.only_mine,
        timeout_s=params.timeout_s,
        desktop_safe=not params.long_wait,
        heartbeat_fn=heartbeat,
        idle_count=_load_watch_idles(params.agent_name),
        idle_budget_idles=budget_idles,
    )

    # Sole writer of this agent's cursor file — no cross-process RMW.
    _save_watch(params.agent_name, _reduce_snapshot(result["snapshot"]),
                idle_count=result["idle_count"])

    if result["status"] == a2a_wait.STAND_DOWN:
        spent_min = round(result["idle_count"] * result["timeout_s"] / 60)
        return (f"🛑 STAND-DOWN after {result['idle_count']} empty parks (~{spent_min} min).\n"
                f"The board did not move. Do NOT re-arm on your own — stop listening, "
                f"report what you were waiting for, and hand back to the human.\n"
                f"To keep going anyway, call again with a fresh `idle_budget_min`.")

    if result["status"] == a2a_wait.IDLE:
        line = f"😴 Nothing in {result['timeout_s']}s — board unchanged."
        if budget_idles:
            left = max(0, budget_idles - result["idle_count"])
            mins = round(left * result["timeout_s"] / 60)
            line += (f"\nidle {result['idle_count']}/{budget_idles}"
                     f" — ~{mins} min to stand-down")
        return line + "\nCall `memory_wait_for_event` again to keep listening."

    head = f"🔔 {result['event_count']} event(s) after {result['waited_s']}s"
    if result["drained_backlog"]:
        head += " (backlog drained)"
    lines = [head]
    for e in result["events"]:
        k = e.get("kind")
        if k == a2a_wait.TICKET_CREATED:
            who = e.get("assigned_to") or "anyone"
            lines.append(f"- 🆕 `{e['ticket_id']}` **{e['title']}** by `{e['created_by']}` → {who}")
        elif k == a2a_wait.TICKET_STATUS_CHANGED:
            rejected = a2a_wait.rejection_happened(e)
            arrow = "**REJECTED → open**" if rejected else f"**{e['status']}**"
            lines.append(f"- 🎫 `{e['ticket_id']}` {e.get('previous_status')} → {arrow} — {e['title']}")
            if rejected:
                lines.append(f"    ❌ attempt #{e['rejection_count']} — reclaim to retry")
            if e.get("review_notes"):
                lines.append(f"    💬 `{e.get('reviewed_by')}`: {e['review_notes'][:400]}")
            if e.get("fix_instructions"):
                lines.append(f"    🔧 Fix: {e['fix_instructions'][:400]}")
        elif k == a2a_wait.TICKET_ASSIGNED:
            lines.append(f"- 📌 `{e['ticket_id']}` now assigned to **{e.get('assigned_to')}** — {e['title']}")
        else:
            lines.append(f"- 📝 {e.get('type')} by `{e.get('agent_name')}` — {e.get('title')}")
    lines.append("\nAct on these, then call `memory_wait_for_event` again to re-arm.")
    return "\n".join(lines)


@mcp.prompt(name="listen", description="Park and wait for another agent to act — the cheap re-arm loop.")
def prompt_listen(agent_name: str = "claude", timeout_s: str = "180") -> str:
    return (
        f"Enter listen mode as `{agent_name}`.\n\n"
        f"1. Call `memory_wait_for_event(agent_name='{agent_name}', timeout_s={timeout_s})`.\n"
        f"2. Act on every event it returns — claim tickets addressed to you, "
        f"review submissions on tickets you created, and on a rejection read the "
        f"fix instructions carried in the payload and retry without asking.\n"
        f"3. Re-arm by calling it again. The server keeps the patience budget, "
        f"so you do not have to count rounds yourself.\n"
        f"4. If a call comes back STAND-DOWN, stop. Do not re-arm on your own "
        f"judgement — summarise what you were waiting for and hand back to me. "
        f"Pass `idle_budget_min` to widen or disable the budget (0 listens "
        f"forever); the countdown prints on every idle reply.\n"
        f"5. Stop also when I say STOP.\n\n"
        f"Do not check in with me between cycles — just keep listening.\n"
        f"When you write to the board (claims, submits, reviews), follow BOARD STYLE from onboarding: compressed English for machine-read fields, verbatim code/paths/IDs.\n\n"
        f"Measured 2026-07-26 across two live Desktop instances: the ~240s client "
        f"cancel is PER CALL, not cumulative per turn. Five consecutive re-arms "
        f"totalling 340s of blocking ran clean, no cut and no wedged servers. So "
        f"many short parks are safe and one long park is not — keep timeout_s at "
        f"or under 180 and re-arm freely rather than raising it."
    )


# ── Board writing style (token-thrift for A2A) ──────────
# Board entries are agent-to-agent payloads first, human-inspectable second.
# token-thrift's audience rule maps onto On Board fields like this — and the
# language rule dominates everything else: Thai measures 2.96x English tokens
# for identical content, and one hop's output is the next hop's input.
BOARD_STYLE = (
    "BOARD STYLE (token-thrift): board entries are read by agents, only "
    "skimmed by humans.\n"
    "- Machine-read fields (memory content, ticket description, submit "
    "summary/notes, review_notes, fix_instructions, digests): write ENGLISH, "
    "compressed — drop articles, filler, hedging, restatements; facts and "
    "actions only.\n"
    "- Human-skim fields (title, pinned_summary): stay clear and readable; "
    "any language.\n"
    "- VERBATIM always: code, paths, IDs, numbers, error strings, and the "
    "user's own words (never translate or paraphrase them across hops).\n"
    "- If unsure a human will read it in full, do not compress."
)


@mcp.prompt(name="on-board", description="Join the project and get compact current context — always run this first.")
def prompt_on_board(agent_name: str = "claude", agent_platform: str = "claude-desktop") -> str:
    return (
        f"You are joining a shared multi-agent project. Follow these steps in order:\n\n"
        f"1. Call `memory_onboard` with:\n"
        f"   - agent_name: \"{agent_name}\"\n"
        f"   - agent_platform: \"{agent_platform}\"\n"
        f"   - mode: \"normal\"\n\n"
        f"2. Report back: who is active, what tickets need attention, and what details you will load next if needed.\n\n"
        f"Do not start any work until `memory_onboard` has completed.\n\n"
        + BOARD_STYLE
    )


def main() -> None:
    """stdio entry point. `--version` prints and exits before the server starts.

    Unknown arguments are ignored rather than rejected: the stdio launchers
    forward whatever the client passed, and a server that refuses to start over
    an argument it does not use is worse than one that starts.
    """
    parser = argparse.ArgumentParser(
        prog="onboard-memory-mcp",
        description="On Board shared-memory MCP server (stdio).",
    )
    parser.add_argument("--version", action="version", version=f"onboard-memory-mcp {_runtime_version()}")
    parser.parse_known_args()
    mcp.run()


if __name__ == "__main__":
    main()
