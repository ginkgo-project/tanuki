"""Who may run Tanuki commands."""

from __future__ import annotations

from tanuki.config import AuthConfig

_MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def is_maintainer(gh, user: str, association: str, cfg: AuthConfig) -> bool:
    """Allowlist if set; else membership in any configured team; else the comment's association."""
    if cfg.allowlist:
        return user.lower() in {u.lower() for u in cfg.allowlist}
    if cfg.teams:
        for team in cfg.teams:
            org, slug = team.split("/", 1)
            if gh.is_team_member(org, slug, user):
                return True
        return False
    return association in _MAINTAINER_ASSOCIATIONS
