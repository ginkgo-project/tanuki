"""In-memory stand-in for tanuki.github.GitHubApp."""

from __future__ import annotations

import hashlib
import json

from tanuki.github import CommentsPage, GitHubError, Unprocessable

BOT = "gko-tanuki[bot]"


class FakeGitHub:
    def __init__(self, reject_inline_once: bool = False, now: str = "2026-12-19T10:00:00Z"):
        self.pulls: dict[tuple[str, int], dict] = {}
        self.comments: dict[str, list[dict]] = {}          # issue comments per repo
        self.reviews: dict[tuple[str, int], list[dict]] = {}
        self.team_members: set[tuple[str, str, str]] = set()  # (org, team slug, user)
        self.reactions: dict[int, dict[int, str]] = {}      # comment id -> {reaction id: content}
        self.calls: list[tuple] = []
        self.reject_inline_once = reject_inline_once
        self.fail: dict[str, GitHubError] = {}               # method name -> error raised once
        self.now = now
        self._next_id = 1000

    # Test helpers

    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def add_pull(self, repo: str, number: int, *, author: str = "carol", state: str = "open",
                 head_sha: str = "h" * 40, base_ref: str = "develop", base_sha: str = "b" * 40,
                 head_repo: str | None = None, head_ref: str = "feature") -> dict:
        pr = {
            "number": number, "state": state, "user": {"login": author},
            "head": {"sha": head_sha, "ref": head_ref, "repo": {"full_name": head_repo or repo}},
            "base": {"sha": base_sha, "ref": base_ref, "repo": {"full_name": repo}},
            "html_url": f"https://github.com/{repo}/pull/{number}",
        }
        self.pulls[(repo, number)] = pr
        return pr

    def add_comment(self, repo: str, number: int, user: str, body: str, *,
                    association: str = "MEMBER", created_at: str | None = None,
                    updated_at: str | None = None, user_type: str = "User") -> dict:
        created = created_at or self.now
        c = {
            "id": self.new_id(), "body": body,
            "user": {"login": user, "type": user_type},
            "author_association": association,
            "created_at": created, "updated_at": updated_at or created,
            "issue_url": f"https://api.github.com/repos/{repo}/issues/{number}",
            "html_url": f"https://github.com/{repo}/pull/{number}#issuecomment-x",
        }
        self.comments.setdefault(repo, []).append(c)
        return c

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        suffix = f"/issues/{number}"
        return [c for c in self.comments.get(repo, []) if c["issue_url"].endswith(suffix)]

    def _record(self, *call):
        self.calls.append(call)
        err = self.fail.pop(call[0], None)
        if err is not None:
            raise err

    # GitHubApp surface

    def installation_token(self, repo: str) -> str:
        self._record("installation_token", repo)
        return "fake-token"

    def newest_comment_id(self, repo: str) -> int:
        self._record("newest_comment_id", repo)
        return max((c["id"] for c in self.comments.get(repo, [])), default=0)

    def list_comments_since(self, repo: str, since: str | None, etag: str | None) -> CommentsPage:
        self._record("list_comments_since", repo, since, etag)
        # Like GitHub, `since` filters on updated_at, so edited old comments come back.
        found = [c for c in self.comments.get(repo, []) if since is None or c["updated_at"] >= since]
        found.sort(key=lambda c: (c["created_at"], c["id"]))
        tag = 'W/"' + hashlib.sha1(json.dumps(found, sort_keys=True).encode()).hexdigest() + '"'
        if etag == tag:
            return CommentsPage([], etag, True)
        return CommentsPage([dict(c) for c in found], tag, False)

    def get_pull(self, repo: str, number: int) -> dict | None:
        self._record("get_pull", repo, number)
        pr = self.pulls.get((repo, number))
        return dict(pr) if pr else None

    def is_team_member(self, org: str, team_slug: str, user: str) -> bool:
        self._record("is_team_member", org, team_slug, user)
        return (org, team_slug, user) in self.team_members

    def add_reaction(self, repo: str, comment_id: int, content: str) -> int:
        self._record("add_reaction", repo, comment_id, content)
        rid = self.new_id()
        self.reactions.setdefault(comment_id, {})[rid] = content
        return rid

    def delete_reaction(self, repo: str, comment_id: int, reaction_id: int) -> None:
        self._record("delete_reaction", repo, comment_id, reaction_id)
        self.reactions.get(comment_id, {}).pop(reaction_id, None)

    def create_issue_comment(self, repo: str, number: int, body: str) -> None:
        self._record("create_issue_comment", repo, number, body)
        self.add_comment(repo, number, BOT, body, association="NONE", user_type="Bot")

    def list_reviews(self, repo: str, number: int) -> list[dict]:
        self._record("list_reviews", repo, number)
        return [dict(r) for r in self.reviews.get((repo, number), [])]

    def list_review_comments(self, repo: str, number: int) -> list[dict]:
        self._record("list_review_comments", repo, number)
        return [c for r in self.reviews.get((repo, number), []) for c in r["comments"]]

    def list_issue_comments(self, repo: str, number: int) -> list[dict]:
        self._record("list_issue_comments", repo, number)
        return [dict(c) for c in self.issue_comments(repo, number)]

    def create_review(self, repo: str, number: int, commit_id: str, body: str,
                      comments: list[dict]) -> dict:
        self._record("create_review", repo, number, commit_id, body, comments)
        if comments and self.reject_inline_once:
            self.reject_inline_once = False
            raise Unprocessable(422, "POST reviews: Line could not be resolved")
        rid = self.new_id()
        review = {
            "id": rid, "body": body, "commit_id": commit_id, "event": "COMMENT",
            "state": "COMMENTED", "user": {"login": BOT, "type": "Bot"},
            "comments": [dict(c) for c in comments],
            "html_url": f"https://github.com/{repo}/pull/{number}#pullrequestreview-{rid}",
        }
        self.reviews.setdefault((repo, number), []).append(review)
        return {k: review[k] for k in ("id", "body", "commit_id", "state", "user", "html_url")}


class FakeProxyAdmin:
    """Stand-in for tanuki.proxy.client.ProxyAdmin; `usage_after` is what unregister returns."""

    def __init__(self, usage_after=None):
        from tanuki.proxy.usage import Usage
        self.usage_after = usage_after or Usage(1000, 200, 0, 0, 0.05, 3)
        self.registered: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def register(self, token, job_id, budget_usd, models):
        self.calls.append(("register", token, job_id, budget_usd, list(models)))
        self.registered[token] = {"job_id": job_id, "budget_usd": budget_usd, "models": list(models)}

    def usage(self, token):
        self.calls.append(("usage", token))
        return self.usage_after

    def unregister(self, token):
        self.calls.append(("unregister", token))
        self.registered.pop(token)
        return self.usage_after


def fake_run_review(structured=None, *, is_error=False, cost_usd=0.05, timed_out=False, exit_code=0,
                    raises=None, seen=None):
    """A run_review stand-in returning a canned AgentResult; records its arguments in `seen`."""
    from tanuki.runner import AgentResult

    def run(paths, cfg, job_token, name, transcript):
        if seen is not None:
            seen.append({"paths": paths, "token": job_token, "name": name,
                         "src_files": sorted(p.name for p in paths.src_dir.iterdir()),
                         "job_files": sorted(p.name for p in paths.job_dir.iterdir())})
        transcript.write_text('{"type":"result"}\n')
        if raises is not None:
            raise raises
        return AgentResult(structured, is_error, cost_usd, timed_out, exit_code, "")
    return run
