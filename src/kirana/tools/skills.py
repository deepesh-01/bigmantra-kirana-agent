"""Skill files: what they are here, and why they are loaded this way.

**A tool is a capability with a rule inside it. A skill is a playbook for
composing tools.** The test that separates them, and the one every file in
``.claude/skills/`` was written against:

    if deleting it can make the books wrong, it is a tool, not a skill.

Skills are prompt material. Prompt material cannot be a guard — the brief says
so, and a model that ignores a paragraph must still be unable to oversell. So
every skill file here is *procedural*: which tool answers which kind of request,
what order things go in, how to phrase a refusal to a shopkeeper, when to ask
instead of guessing. Delete all six and the store stays correct; it just gets
clumsier and asks worse questions.

Loading, and why not the CLI's own Skill tool
---------------------------------------------
Claude Code discovers ``.claude/skills/`` only when ``setting_sources`` includes
``"project"``. Turning that on in this repository would also pull in this
repo's ``CLAUDE.md`` and — worse — the five *developer* subagents in
``.claude/agents/`` (``adversarial-auditor``, ``artifacts-engineer`` …), which
would silently become available to a shopkeeper agent. That is not a
hypothetical: ``_apply_skills_defaults`` in the installed SDK sets
``setting_sources = ["user", "project"]`` whenever ``skills`` is set and
``setting_sources`` is ``None``.

So the files are written in the standard SKILL.md format — frontmatter ``name``
and ``description``, markdown body — and served through our own MCP tool
:func:`read_skill`, with the index injected into the system prompt. The harness
keeps ``setting_sources=None`` and stays isolated. If that trade ever changes,
the same files work unmodified with the built-in Skill tool.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .context import ToolContext
from .envelope import RefusalCode, ToolResult, ok, refuse
from .registry import register
from .schema import obj, string

__all__ = ["Skill", "load_skills", "skill_index", "skills_dir"]

_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    body: str
    path: Path


def skills_dir() -> Path:
    override = os.environ.get("KIRANA_SKILLS_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / ".claude" / "skills"


@lru_cache(maxsize=1)
def _cached(root: str) -> tuple[Skill, ...]:
    out: list[Skill] = []
    base = Path(root)
    if not base.is_dir():
        return ()
    for path in sorted(base.glob("*/SKILL.md")):
        text = path.read_text(encoding="utf-8")
        name, description = path.parent.name, ""
        m = _FRONTMATTER.match(text)
        body = text
        if m:
            body = text[m.end():]
            for line in m.group(1).splitlines():
                key, _, value = line.partition(":")
                if key.strip() == "name" and value.strip():
                    name = value.strip()
                elif key.strip() == "description":
                    description = value.strip()
        out.append(Skill(name, description, body.strip(), path))
    return tuple(out)


def load_skills() -> tuple[Skill, ...]:
    """Every skill on disk. Cached; call ``load_skills.cache_clear`` in tests."""
    return _cached(str(skills_dir()))


load_skills.cache_clear = _cached.cache_clear  # type: ignore[attr-defined]


def skill_index() -> str:
    """The block the harness puts in the system prompt: names and one-liners only.

    Progressive disclosure. The bodies are ~500 words each; the index is ~120
    words total, and ``read_skill`` fetches a body only when the model decides
    the situation calls for it.
    """
    skills = load_skills()
    if not skills:  # pragma: no cover
        return ""
    lines = ["Playbooks available through read_skill(name):"]
    lines += [f"- {s.name}: {s.description}" for s in skills]
    return "\n".join(lines)


@register(
    "read_skill",
    skill="meta",
    mutating=False,
    rules=("skills carry no enforcement; deleting one cannot make the books wrong",),
    description=(
        "Open one of the shop's playbooks — a short procedural note on how to handle a "
        "kind of request (billing, inventory, khata, reporting, documents, "
        "preferences). Read the relevant one when a request is more than a single tool "
        "call. Playbooks are advice on sequencing and phrasing; the rules themselves "
        "are enforced by the tools, so a playbook can never permit something a tool "
        "refuses."
    ),
    schema=obj({"name": string("Playbook name from the index in your instructions.")},
               required=["name"]),
)
def read_skill(ctx: ToolContext, conn: sqlite3.Connection, *, name: str) -> ToolResult:
    wanted = str(name).strip().lower()
    skills = load_skills()
    for skill in skills:
        if skill.name.lower() == wanted or skill.path.parent.name.lower() == wanted:
            return ok("read_skill", {"name": skill.name,
                                     "description": skill.description,
                                     "body": skill.body})
    return refuse(
        "read_skill", RefusalCode.INVALID_ARGUMENT,
        f"There is no playbook called {name!r}.",
        details={"available": [{"name": s.name, "description": s.description}
                               for s in skills]},
        next_steps=[("Pick one of the available playbooks, or just call the tools "
                    "directly — the rules are in the tools, not the playbooks.")],
    )
