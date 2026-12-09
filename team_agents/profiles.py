"""Discover agents from Markdown. Definitions describe work, never grant tools."""

from dataclasses import dataclass
import re

from . import ROLES_DIR

CONFIG_DIR = ROLES_DIR.parent.parent / "config"
CREW_PHASES = ("discovery", "assurance", "readiness")
# Host-interpreted markers. Each one can only add a check to a run, never a permission.
POLICIES = frozenset({"defensive_security_review"})
ROLE_ID = re.compile(r"[a-z][a-z0-9_]*\Z")
SECTION = re.compile(r"(?m)^##[ \t]+([^\n]+)[ \t]*$")


@dataclass(frozen=True)
class Profile:
    role: str
    goal: str
    persona: str
    capabilities: tuple[str, ...]
    markdown: str
    crew_phase: str | None
    key: str = ""
    defaults: tuple[str, ...] = ()  # host jobs this agent fills when nobody else is chosen
    policies: tuple[str, ...] = ()
    name: str = ""  # optional display name, independent of the role title

    def instructions(self):
        return (
            "Role capabilities are responsibilities, not permissions. Follow the workflow's "
            "input and output contract and do not claim actions you did not take. Where this "
            "definition conflicts with the job contract, the contract wins.\n\n"
            + self.markdown
        )


def _items(parts, name):
    return tuple(line[2:].strip() for line in parts.get(name, "").splitlines()
                 if line.startswith("- ") and line[2:].strip())


def read_profile(path):
    text = path.read_text(encoding="utf-8").strip()
    if not text or not ROLE_ID.fullmatch(path.stem):
        raise ValueError(f"Invalid agent definition: {path.name}. Use a nonempty snake_case Markdown file.")
    lines = text.splitlines()
    title = re.fullmatch(r"#\s+(.+)", lines[0])
    role = title.group(1).strip() if title else path.stem.replace("_", " ").title()
    body = "\n".join(lines[1:] if title else lines).strip()
    if not role or not body:
        raise ValueError(f"Missing instructions in {path.name}.")
    sections = SECTION.split(body)
    parts = {name.strip().casefold(): value.strip() for name, value in zip(sections[1::2], sections[2::2])}
    goal = parts.get("goal") or (body.split("\n\n", 1)[0] if not body.startswith("#") else role)
    phase = parts.get("crew phase")
    if phase is not None and phase not in CREW_PHASES:
        raise ValueError(f"Invalid Crew Phase in {path.name}.")
    policies = _items(parts, "policy")
    if set(policies) - POLICIES:
        raise ValueError(f"Unknown Policy in {path.name}. Known: {', '.join(sorted(POLICIES))}.")
    return Profile(role, goal, parts.get("persona", ""), _items(parts, "capabilities"), text, phase,
                   path.stem, _items(parts, "default for"), policies,
                   " ".join(parts.get("name", "").split()))


# Names the runner uses itself.
_RESERVED = {"security_review"}


def load_profiles():
    profiles = {
        path.stem: read_profile(path)
        for path in sorted(ROLES_DIR.glob("*.md"))
        if path.is_file() and not path.is_symlink()
    }
    # An agent's title names its stage and memory folder, so no two may collide.
    seen = {}
    for key, profile in profiles.items():
        name = re.sub(r"[^a-z0-9]+", "_", profile.role.casefold()).strip("_")
        if name in seen or name in _RESERVED or name.endswith(("_memory", "_tool_choice")):
            other = f" ({seen[name]}.md already uses it)" if name in seen else ""
            raise ValueError(f"{key}.md needs a different title than {profile.role!r}{other}.")
        seen[name] = key
    return profiles


def default_agent(job, roster=None):
    """The one agent whose Markdown lists this host job under ## Default For."""
    roster = load_profiles() if roster is None else roster
    holders = [key for key, profile in roster.items() if job in profile.defaults]
    if len(holders) != 1:
        raise ValueError(f"Exactly one agent definition must list '- {job}' under "
                         f"## Default For; found {len(holders)}.")
    return holders[0]


def job_profile(job):
    """The Markdown-configured default for a standalone or baseline run."""
    roster = load_profiles()
    return roster[default_agent(job, roster)]


def instructions_for(key):
    # Never allow an arbitrary path or an indirect fetch.
    if not isinstance(key, str) or not ROLE_ID.fullmatch(key):
        raise ValueError("Invalid agent ID.")
    path = ROLES_DIR / f"{key}.md"
    if path.is_symlink() or not path.is_file():
        raise KeyError(key)
    return read_profile(path).instructions()
