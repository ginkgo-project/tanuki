"""GitHub REST client authenticated as the gko-tanuki App."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx
import jwt

_WAITS = (1, 2, 4)
_TOKEN_MARGIN_S = 300


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub {status}: {message}")
        self.status = status


class Unprocessable(GitHubError):
    """HTTP 422, e.g. an inline comment on a line outside the diff."""


@dataclass(frozen=True)
class CommentsPage:
    comments: list[dict]
    etag: str | None
    not_modified: bool


def _parse_time(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class GitHubApp:
    def __init__(self, app_id: int, private_key_pem: str, api_url: str = "https://api.github.com",
                 http: httpx.Client | None = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.app_id = app_id
        self._key = private_key_pem
        self._api = api_url.rstrip("/")
        self._http = http or httpx.Client(timeout=30)
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._installations: dict[str, int] = {}
        self._tokens: dict[int, tuple[str, float]] = {}

    # Authentication

    def app_jwt(self) -> str:
        now = int(self._clock())
        claims = {"iat": now - 60, "exp": now + 540, "iss": str(self.app_id)}
        return jwt.encode(claims, self._key, algorithm="RS256")

    def _installation_id(self, owner_path: str) -> int:
        """owner_path is 'repos/<owner>/<name>' or 'orgs/<org>'."""
        with self._lock:
            cached = self._installations.get(owner_path)
        if cached is not None:
            return cached
        r = self._send("GET", f"/{owner_path}/installation", auth=f"Bearer {self.app_jwt()}")
        self._check(r, "GET", owner_path)
        inst = int(r.json()["id"])
        with self._lock:
            self._installations[owner_path] = inst
        return inst

    def _token_for(self, owner_path: str) -> str:
        inst = self._installation_id(owner_path)
        with self._lock:
            cached = self._tokens.get(inst)
            if cached and self._clock() < cached[1] - _TOKEN_MARGIN_S:
                return cached[0]
        r = self._send("POST", f"/app/installations/{inst}/access_tokens",
                       auth=f"Bearer {self.app_jwt()}")
        self._check(r, "POST", "access_tokens")
        data = r.json()
        with self._lock:
            self._tokens[inst] = (data["token"], _parse_time(data["expires_at"]))
        return data["token"]

    def installation_token(self, repo: str) -> str:
        return self._token_for(f"repos/{repo}")

    def _forget(self, owner_path: str) -> None:
        with self._lock:
            inst = self._installations.pop(owner_path, None)
            if inst is not None:
                self._tokens.pop(inst, None)

    # Transport

    def _send(self, method: str, url: str, *, auth: str, params: dict | None = None,
              json: dict | None = None, headers: dict | None = None,
              idempotent: bool = True) -> httpx.Response:
        if url.startswith("/"):
            url = self._api + url
        h = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "gko-tanuki",
            "Authorization": auth,
            **(headers or {}),
        }
        for attempt in range(len(_WAITS) + 1):
            last = attempt == len(_WAITS)
            try:
                r = self._http.request(method, url, params=params, json=json, headers=h)
            except httpx.TransportError as e:
                # A request that may have reached GitHub is not repeated unless it is idempotent.
                never_sent = isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                if last or not (idempotent or never_sent):
                    raise GitHubError(0, f"{method} {url}: {type(e).__name__}") from None
                self._sleep(_WAITS[attempt])
                continue
            if r.status_code >= 500 and idempotent and not last:
                self._sleep(_WAITS[attempt])
                continue
            return r
        raise AssertionError("unreachable")

    @staticmethod
    def _check(r: httpx.Response, method: str, what: str, ok: tuple[int, ...] = (200, 201, 204)) -> None:
        if r.status_code in ok:
            return
        try:
            message = r.json().get("message", "")
        except ValueError:
            message = ""
        text = f"{method} {what}: {message}"[:300]
        if r.status_code == 422:
            raise Unprocessable(422, text)
        raise GitHubError(r.status_code, text)

    def _call(self, method: str, path: str, owner_path: str, *, ok=(200, 201, 204),
              idempotent: bool = True, **kw) -> httpx.Response:
        r = self._send(method, path, auth=f"token {self._token_for(owner_path)}",
                       idempotent=idempotent, **kw)
        if r.status_code == 401:
            self._forget(owner_path)
        self._check(r, method, path, ok)
        return r

    def _paginate(self, path: str, repo: str, params: dict) -> list[dict]:
        items: list[dict] = []
        r = self._call("GET", path, f"repos/{repo}", params={**params, "per_page": 100})
        while True:
            items.extend(r.json())
            nxt = r.links.get("next", {}).get("url")
            if not nxt:
                return items
            r = self._call("GET", nxt, f"repos/{repo}")

    # API

    def newest_comment_id(self, repo: str) -> int:
        r = self._call("GET", f"/repos/{repo}/issues/comments", f"repos/{repo}",
                       params={"sort": "created", "direction": "desc", "per_page": 1})
        items = r.json()
        return int(items[0]["id"]) if items else 0

    def list_comments_since(self, repo: str, since: str | None, etag: str | None) -> CommentsPage:
        params = {"sort": "created", "direction": "asc", "per_page": 100}
        if since:
            params["since"] = since
        headers = {"If-None-Match": etag} if etag else None
        r = self._call("GET", f"/repos/{repo}/issues/comments", f"repos/{repo}",
                       params=params, headers=headers, ok=(200, 304))
        if r.status_code == 304:
            return CommentsPage([], etag, True)
        first_etag = r.headers.get("ETag")
        comments = list(r.json())
        while nxt := r.links.get("next", {}).get("url"):
            r = self._call("GET", nxt, f"repos/{repo}")
            comments.extend(r.json())
        return CommentsPage(comments, first_etag, False)

    def get_pull(self, repo: str, number: int) -> dict | None:
        r = self._call("GET", f"/repos/{repo}/pulls/{number}", f"repos/{repo}", ok=(200, 404))
        return None if r.status_code == 404 else r.json()

    def is_team_member(self, org: str, team_slug: str, user: str) -> bool:
        r = self._call("GET", f"/orgs/{org}/teams/{team_slug}/memberships/{user}",
                       f"orgs/{org}", ok=(200, 404))
        return r.status_code == 200 and r.json().get("state") == "active"

    def add_reaction(self, repo: str, comment_id: int, content: str) -> int:
        r = self._call("POST", f"/repos/{repo}/issues/comments/{comment_id}/reactions",
                       f"repos/{repo}", json={"content": content})
        return int(r.json()["id"])

    def delete_reaction(self, repo: str, comment_id: int, reaction_id: int) -> None:
        self._call("DELETE", f"/repos/{repo}/issues/comments/{comment_id}/reactions/{reaction_id}",
                   f"repos/{repo}", ok=(204, 404))

    def create_issue_comment(self, repo: str, number: int, body: str) -> None:
        self._call("POST", f"/repos/{repo}/issues/{number}/comments", f"repos/{repo}",
                   json={"body": body}, idempotent=False)

    def list_reviews(self, repo: str, number: int) -> list[dict]:
        return self._paginate(f"/repos/{repo}/pulls/{number}/reviews", repo, {})

    def list_review_comments(self, repo: str, number: int) -> list[dict]:
        return self._paginate(f"/repos/{repo}/pulls/{number}/comments", repo, {})

    def list_issue_comments(self, repo: str, number: int) -> list[dict]:
        return self._paginate(f"/repos/{repo}/issues/{number}/comments", repo, {})

    def create_review(self, repo: str, number: int, commit_id: str, body: str,
                      comments: list[dict]) -> dict:
        r = self._call("POST", f"/repos/{repo}/pulls/{number}/reviews", f"repos/{repo}",
                       json={"commit_id": commit_id, "body": body, "event": "COMMENT",
                             "comments": comments},
                       idempotent=False)
        return r.json()
