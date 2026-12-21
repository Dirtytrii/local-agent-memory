"""Single-port read-only MCP Scope Filter, pre-retrieval scoping, and Form B client config.

Guarantees (D1 & §4.2):
- Resolves scope ceiling from URL query (?profile=... / ?scope=...) and explicit tool args (scope / cwd).
- Tool args may narrow a URL-bound ceiling, NEVER expand beyond it.
- Hard-rejects all_projects=true, wildcards, unscoped blind scans, traversal, and all write tools.
- Filters allowed files BEFORE retrieval, partitions cache by frozenset(scopes), and restricts
  context/wikilink expansion and offline _index.md fallback strictly to active scopes.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .archive_store import fts_tokenize

READ_ONLY_TOOLS = frozenset({"bm_search", "bm_read", "bm_context", "bm_list", "bm_find"})
WRITE_TOOLS = frozenset({"bm_write", "bm_edit", "bm_move", "bm_delete", "bm_project_delete"})
SCOPE_TOKEN_RE = re.compile(r"^(?:global|(?:domain|project):[a-z0-9][a-z0-9_-]*)$")
EXCLUDED_SEGMENTS = frozenset({"restricted", "no_dream", "agentmemoryrestricted", "pending", "archive", "scripts"})
MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)#\s]+)")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")


class ScopeDeniedError(PermissionError):
    """Raised when an MCP request violates read-only or Scope isolation rules."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _normalize_cwd(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/").rstrip("/")
    return cleaned.casefold() if os.name == "nt" else cleaned


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    norm = text.replace("\r\n", "\n")
    if not norm.startswith("---\n"):
        return {}, norm
    end = norm.find("\n---", 4)
    if end < 0:
        return {}, norm
    fm_block = norm[4:end]
    body_start = norm.find("\n", end + 4)
    body = norm[body_start + 1 :] if body_start >= 0 else ""
    fm: dict[str, str] = {}
    for line in fm_block.splitlines():
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split(":", 1)
        fm[k.strip()] = v.strip().strip('"').strip("'")
    return fm, body


def validate_scope_token(token: str) -> str:
    val = str(token or "").strip()
    if not val or val in {"*", "all", "unscoped"} or ".." in val or not SCOPE_TOKEN_RE.fullmatch(val):
        raise ScopeDeniedError("invalid_scope")
    return val


@dataclass(frozen=True)
class ScopeRegistry:
    """Local trusted mapping of repo cwd -> project, project -> domains, and Hermes profile bindings."""

    vault_root: Path
    projects_root: Path | None = None
    cwd_mappings: dict[str, str] = field(default_factory=dict)
    project_domains: dict[str, tuple[str, ...]] = field(default_factory=dict)
    profile_bindings: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, path: Path) -> "ScopeRegistry":
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        vault_root = Path(data["vault_root"])
        projects_root = Path(data["projects_root"]) if data.get("projects_root") else None
        cwd_map = {str(k): str(v) for k, v in (data.get("cwd_mappings") or {}).items()}
        proj_dom = {
            str(k): tuple(str(x) for x in v)
            for k, v in (data.get("project_domains") or {}).items()
        }
        prof_bind = {
            str(k): tuple(str(x) for x in v)
            for k, v in (data.get("profile_bindings") or {}).items()
        }
        return cls(
            vault_root=vault_root,
            projects_root=projects_root,
            cwd_mappings=cwd_map,
            project_domains=proj_dom,
            profile_bindings=prof_bind,
        )

    def match_cwd_project(self, cwd: str) -> str | None:
        norm = _normalize_cwd(cwd)
        if not norm:
            return None
        best_match: tuple[int, str] | None = None
        for prefix, proj_scope in self.cwd_mappings.items():
            p_norm = _normalize_cwd(prefix)
            if norm == p_norm or norm.startswith(p_norm + "/"):
                cand = (len(p_norm), validate_scope_token(proj_scope))
                if best_match is None or cand[0] > best_match[0]:
                    best_match = cand
        return best_match[1] if best_match is not None else None


def _expand_scopes(scopes: Sequence[str], registry: ScopeRegistry) -> set[str]:
    expanded: set[str] = set()
    for raw in scopes:
        tok = validate_scope_token(raw)
        expanded.add(tok)
        if tok.startswith("project:"):
            for linked in registry.project_domains.get(tok, ()):
                expanded.add(validate_scope_token(linked))
    return expanded


def _parse_scope_arg(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        for item in raw:
            out.extend(_parse_scope_arg(item))
        return out
    raise ScopeDeniedError("invalid_scope")


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().casefold() in {"true", "1", "yes"}
    return False


def resolve_request_scopes(
    url_query: dict[str, list[str]],
    tool_name: str,
    tool_args: dict[str, Any],
    registry: ScopeRegistry,
) -> tuple[str, ...]:
    """Enforce read-only tool allowlist and resolve active scopes before any retrieval."""
    if tool_name in WRITE_TOOLS:
        raise ScopeDeniedError("read_only_enforced")
    if tool_name == "bm_project" and str(tool_args.get("command", "")).strip().casefold() == "create":
        raise ScopeDeniedError("read_only_enforced")
    if tool_name not in READ_ONLY_TOOLS:
        raise ScopeDeniedError("read_only_enforced")

    if _is_truthy(tool_args.get("all_projects")):
        raise ScopeDeniedError("all_projects_forbidden")
    if any(_is_truthy(v) for v in url_query.get("all_projects", [])):
        raise ScopeDeniedError("all_projects_forbidden")

    bound_raw: list[str] = []
    for prof in url_query.get("profile", []):
        if prof not in registry.profile_bindings:
            raise ScopeDeniedError("unknown_profile")
        bound_raw.extend(registry.profile_bindings[prof])
    for qs_scope in url_query.get("scope", []):
        bound_raw.extend(_parse_scope_arg(qs_scope))
    bound_scopes = _expand_scopes(bound_raw, registry) if bound_raw else set()

    req_raw = _parse_scope_arg(tool_args.get("scope"))
    cwd_arg = str(tool_args.get("cwd") or "").strip()
    if cwd_arg:
        matched_proj = registry.match_cwd_project(cwd_arg)
        if matched_proj is None and not req_raw and not bound_scopes:
            raise ScopeDeniedError("unscoped_query_denied")
        if matched_proj is not None:
            req_raw.append(matched_proj)
    req_scopes = _expand_scopes(req_raw, registry) if req_raw else set()

    if bound_scopes:
        if req_scopes:
            if not req_scopes.issubset(bound_scopes):
                raise ScopeDeniedError("scope_escalation_forbidden")
            return tuple(sorted(req_scopes))
        return tuple(sorted(bound_scopes))

    if not req_scopes:
        raise ScopeDeniedError("unscoped_query_denied")
    return tuple(sorted(req_scopes))


def _is_safe_md_file(candidate: Path, base_root: Path) -> tuple[bool, Path | None]:
    if any(part.casefold() in EXCLUDED_SEGMENTS for part in candidate.parts):
        return False, None
    try:
        resolved_root = base_root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(resolved_root)
    except (ValueError, OSError, RuntimeError):
        return False, None
    if any(part.casefold() in EXCLUDED_SEGMENTS for part in resolved.parts):
        return False, None
    if not resolved.is_file() or resolved.suffix.casefold() != ".md":
        return False, None
    return True, resolved


def _is_active_readable_card(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    fm, _ = _parse_frontmatter(text)
    if fm.get("sensitivity", "normal").casefold() == "restricted":
        return False
    if fm.get("status", "active").casefold() in {"archived", "superseded"}:
        return False
    return True


def allowed_files_for_scopes(scopes: Sequence[str], registry: ScopeRegistry) -> dict[str, Path]:
    """Enumerate ONLY markdown files permitted by `scopes` BEFORE any search or read."""
    allowed: dict[str, Path] = {}
    vroot = registry.vault_root
    if not vroot.exists():
        return allowed

    for sc in scopes:
        tok = validate_scope_token(sc)
        if tok.startswith("domain:"):
            dom = tok.split(":", 1)[1]
            dom_dir = vroot / "domains" / dom
            if not dom_dir.is_dir():
                continue
            for md in sorted(dom_dir.glob("*.md")):
                ok, resolved = _is_safe_md_file(md, vroot)
                if ok and resolved is not None and _is_active_readable_card(resolved):
                    rel = resolved.relative_to(vroot.resolve()).as_posix()
                    allowed[rel] = resolved
        elif tok == "global":
            g_dir = vroot / "domains" / "global"
            if g_dir.is_dir():
                for md in sorted(g_dir.glob("*.md")):
                    ok, resolved = _is_safe_md_file(md, vroot)
                    if ok and resolved is not None and _is_active_readable_card(resolved):
                        rel = resolved.relative_to(vroot.resolve()).as_posix()
                        allowed[rel] = resolved
            domains_dir = vroot / "domains"
            if domains_dir.is_dir():
                for md in sorted(domains_dir.rglob("*.md")):
                    ok, resolved = _is_safe_md_file(md, vroot)
                    if not ok or resolved is None:
                        continue
                    try:
                        fm, _ = _parse_frontmatter(resolved.read_text(encoding="utf-8-sig"))
                    except OSError:
                        continue
                    if (
                        fm.get("scope") == "global"
                        and fm.get("sensitivity", "normal") == "normal"
                        and fm.get("status", "active") == "active"
                    ):
                        rel = resolved.relative_to(vroot.resolve()).as_posix()
                        allowed[rel] = resolved
        elif tok.startswith("project:") and registry.projects_root is not None:
            proj = tok.split(":", 1)[1]
            p_root = registry.projects_root
            p_dir = p_root / proj
            if not p_dir.is_dir():
                continue
            for md in sorted(p_dir.rglob("*.md")):
                ok, resolved = _is_safe_md_file(md, p_root)
                if ok and resolved is not None and _is_active_readable_card(resolved):
                    rel = f"projects/{proj}/" + resolved.relative_to(p_dir.resolve()).as_posix()
                    allowed[rel] = resolved
    return allowed


def _score_query(query: str, text: str) -> float:
    q_tokens = set(fts_tokenize(query).casefold().split())
    if not q_tokens:
        return 0.0
    t_tokens = fts_tokenize(text).casefold().split()
    if not t_tokens:
        return 0.0
    counts: dict[str, int] = {}
    for tok in t_tokens:
        counts[tok] = counts.get(tok, 0) + 1
    hits = sum(counts.get(qt, 0) for qt in q_tokens)
    coverage = sum(1 for qt in q_tokens if qt in counts) / len(q_tokens)
    if hits == 0:
        return 0.0
    return round(coverage * 2.0 + min(hits, 20) * 0.1, 4)


class ScopedVaultRetriever:
    """Pre-filtered read-only retriever with scope-partitioned cache."""

    def __init__(self, registry: ScopeRegistry) -> None:
        self.registry = registry
        self._cache: dict[tuple[frozenset[str], str, str], Any] = {}

    def _allowed(self, scopes: Sequence[str]) -> dict[str, Path]:
        return allowed_files_for_scopes(scopes, self.registry)

    def _match_identifier(self, allowed: dict[str, Path], identifier: str) -> tuple[str, Path] | None:
        raw = str(identifier or "").strip().replace("\\", "/")
        if not raw or ".." in raw.split("/"):
            return None
        low = raw.casefold()
        for rel, path in allowed.items():
            if rel.casefold() == low or path.name.casefold() == low or path.stem.casefold() == low:
                return rel, path
            try:
                fm, _ = _parse_frontmatter(path.read_text(encoding="utf-8-sig"))
            except OSError:
                continue
            if fm.get("permalink", "").casefold() == low:
                return rel, path
        return None

    def list_files(self, scopes: Sequence[str]) -> dict[str, Any]:
        allowed = self._allowed(scopes)
        items = []
        for rel, path in sorted(allowed.items()):
            fm, _ = _parse_frontmatter(path.read_text(encoding="utf-8-sig"))
            items.append(
                {
                    "path": rel,
                    "permalink": fm.get("permalink", path.stem),
                    "title": fm.get("title", path.stem),
                    "kind": fm.get("kind", "card"),
                }
            )
        return {"scopes": list(scopes), "count": len(items), "items": items}

    def search(self, scopes: Sequence[str], query: str, *, limit: int = 10) -> dict[str, Any]:
        scope_key = frozenset(scopes)
        cache_key = (scope_key, "search", f"{query.strip()}::{int(limit)}")
        if cache_key in self._cache:
            cached = dict(self._cache[cache_key])
            cached["cache_hit"] = True
            return cached

        allowed = self._allowed(scopes)
        scored: list[dict[str, Any]] = []
        for rel, path in allowed.items():
            try:
                content = path.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            fm, body = _parse_frontmatter(content)
            score = _score_query(query, f"{fm.get('title', '')} {fm.get('aliases', '')} {body}")
            if score > 0:
                snippet = " ".join(ln.strip() for ln in body.splitlines() if ln.strip())[:240]
                scored.append(
                    {
                        "path": rel,
                        "permalink": fm.get("permalink", path.stem),
                        "title": fm.get("title", path.stem),
                        "score": score,
                        "snippet": snippet,
                    }
                )
        scored.sort(key=lambda x: (-x["score"], x["path"]))
        results = scored[: max(1, min(int(limit), 50))]
        fallback_mode = ""
        if not results:
            # Offline fallback strictly limited to _index.md files inside allowed scopes.
            fallback_mode = "scoped_index"
            for rel, path in sorted(allowed.items()):
                if path.name.casefold() != "_index.md":
                    continue
                fm, body = _parse_frontmatter(path.read_text(encoding="utf-8-sig"))
                results.append(
                    {
                        "path": rel,
                        "permalink": fm.get("permalink", path.stem),
                        "title": fm.get("title", path.stem),
                        "score": 0.0,
                        "snippet": body.strip()[:240],
                    }
                )
        payload = {
            "scopes": list(scopes),
            "query": query,
            "fallback_mode": fallback_mode,
            "cache_hit": False,
            "count": len(results),
            "results": results,
        }
        self._cache[cache_key] = dict(payload)
        return payload

    def read(self, scopes: Sequence[str], identifier: str) -> dict[str, Any]:
        allowed = self._allowed(scopes)
        matched = self._match_identifier(allowed, identifier)
        if matched is None:
            raise ScopeDeniedError("out_of_scope_read_denied")
        rel, path = matched
        content = path.read_text(encoding="utf-8-sig")
        fm, body = _parse_frontmatter(content)
        return {
            "scopes": list(scopes),
            "path": rel,
            "permalink": fm.get("permalink", path.stem),
            "title": fm.get("title", path.stem),
            "content": body.strip(),
        }

    def context(self, scopes: Sequence[str], identifier: str) -> dict[str, Any]:
        allowed = self._allowed(scopes)
        primary = self.read(scopes, identifier)
        body = primary["content"]
        raw_targets: list[str] = []
        raw_targets.extend(m.group(1).strip() for m in MD_LINK_RE.finditer(body))
        raw_targets.extend(m.group(1).strip() for m in WIKILINK_RE.finditer(body))

        related: list[dict[str, Any]] = []
        seen_paths: set[str] = {primary["path"]}
        blocked_links = 0
        for tgt in raw_targets:
            if tgt.startswith(("http://", "https://", "mailto:")):
                continue
            matched = self._match_identifier(allowed, tgt)
            if matched is None:
                blocked_links += 1
                continue
            rel, path = matched
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            fm, link_body = _parse_frontmatter(path.read_text(encoding="utf-8-sig"))
            related.append(
                {
                    "path": rel,
                    "permalink": fm.get("permalink", path.stem),
                    "title": fm.get("title", path.stem),
                    "snippet": link_body.strip()[:200],
                }
            )
        return {
            "scopes": list(scopes),
            "primary": primary,
            "related": related,
            "blocked_links_count": blocked_links,
        }


def generate_mcp_client_config(
    registry: ScopeRegistry,
    *,
    base_url: str = "http://127.0.0.1:8765/mcp",
    client: str,
    profile: str = "",
    scope: str = "",
) -> dict[str, Any]:
    """Generate Form B copy-ready MCP config and exact currently visible card list."""
    query: dict[str, list[str]] = {}
    if profile:
        query["profile"] = [profile]
    if scope:
        query["scope"] = [scope]
    active_scopes = resolve_request_scopes(query, "bm_list", {}, registry)
    qs = urllib.parse.urlencode(
        [("profile", profile)] if profile else [("scope", ",".join(active_scopes))]
    )
    bound_url = f"{base_url}?{qs}"
    retriever = ScopedVaultRetriever(registry)
    visible = retriever.list_files(active_scopes)["items"]

    cl = client.strip().casefold()
    if cl == "hermes":
        snippet = json.dumps({"mcp_servers": {"agent-memory": {"url": bound_url}}}, ensure_ascii=False, indent=2)
    elif cl == "codex":
        snippet = (
            f'[mcp_servers.agent-memory]\nurl = "{base_url}"\n\n'
            f'[mcp_servers.agent-memory.tools.bm_search]\napproval_mode = "approve"\n'
            f'[mcp_servers.agent-memory.tools.bm_read]\napproval_mode = "approve"\n'
            f'[mcp_servers.agent-memory.tools.bm_context]\napproval_mode = "approve"\n'
            f'[mcp_servers.agent-memory.tools.bm_list]\napproval_mode = "approve"\n'
            f'[mcp_servers.agent-memory.tools.bm_find]\napproval_mode = "approve"'
        )
    else:
        snippet = json.dumps(
            {"mcpServers": {"agent-memory": {"serverUrl": bound_url if profile else base_url}}},
            ensure_ascii=False,
            indent=2,
        )
    return {
        "form": "mcp_direct_connect",
        "client": cl,
        "profile": profile,
        "scopes": list(active_scopes),
        "url": bound_url if (cl == "hermes" or profile) else base_url,
        "config_snippet": snippet,
        "visible_card_count": len(visible),
        "visible_cards": visible,
    }
