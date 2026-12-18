import json

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tanuki.github import GitHubApp, GitHubError, Unprocessable

API = "https://api.github.test"
REPO = "o/r"


@pytest.fixture(scope="module")
def key():
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()).decode()
    return k, pem


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def app(key, clock, sleeps):
    return GitHubApp(42, key[1], api_url=API, clock=clock, sleep=sleeps.append)


def token_routes(mock, clock, expires_in=3600):
    mock.get(f"{API}/repos/{REPO}/installation").respond(200, json={"id": 7})
    from datetime import datetime, timezone
    exp = datetime.fromtimestamp(clock.t + expires_in, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return mock.post(f"{API}/app/installations/7/access_tokens").respond(201, json={"token": "tok", "expires_at": exp})


def test_jwt_claims(app, key, clock):
    claims = jwt.decode(app.app_jwt(), key[0].public_key(), algorithms=["RS256"],
                        options={"verify_exp": False, "verify_iat": False})
    assert claims == {"iss": "42", "iat": int(clock.t) - 60, "exp": int(clock.t) + 540}


def test_installation_token_cached_until_expiry(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        route = token_routes(mock, clock)
        assert app.installation_token(REPO) == "tok"
        assert app.installation_token(REPO) == "tok"
        assert route.call_count == 1
        clock.t += 3600 - 299
        app.installation_token(REPO)
        assert route.call_count == 2


def test_headers_and_auth(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.get(f"{API}/repos/{REPO}/pulls/5").respond(200, json={"number": 5})
        app.get_pull(REPO, 5)
        h = route.calls.last.request.headers
        assert h["Authorization"] == "token tok"
        assert h["Accept"] == "application/vnd.github+json"
        assert h["X-GitHub-Api-Version"] == "2022-11-28" and h["User-Agent"] == "gko-tanuki"


def test_comments_pagination_and_etag(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        page2 = f"{API}/repositories/1/issues/comments?page=2"
        first = mock.get(f"{API}/repos/{REPO}/issues/comments").respond(
            200, json=[{"id": 1}], headers={"ETag": 'W/"e1"', "Link": f'<{page2}>; rel="next"'})
        mock.get(page2).respond(200, json=[{"id": 2}], headers={"ETag": 'W/"e2"'})
        page = app.list_comments_since(REPO, "2026-12-19T10:00:00Z", 'W/"old"')
        assert [c["id"] for c in page.comments] == [1, 2]
        assert page.etag == 'W/"e1"' and not page.not_modified
        req = first.calls.last.request
        assert req.headers["If-None-Match"] == 'W/"old"'
        assert dict(req.url.params) == {"sort": "created", "direction": "asc", "per_page": "100",
                                        "since": "2026-12-19T10:00:00Z"}


def test_comments_not_modified(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        mock.get(f"{API}/repos/{REPO}/issues/comments").respond(304)
        page = app.list_comments_since(REPO, None, 'W/"e1"')
        assert page.not_modified and page.comments == [] and page.etag == 'W/"e1"'


def test_newest_comment_id(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.get(f"{API}/repos/{REPO}/issues/comments").respond(200, json=[{"id": 99}])
        assert app.newest_comment_id(REPO) == 99
        assert dict(route.calls.last.request.url.params) == {"sort": "created", "direction": "desc", "per_page": "1"}
        route.respond(200, json=[])
        assert app.newest_comment_id(REPO) == 0


def test_get_pull_404_is_none(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        mock.get(f"{API}/repos/{REPO}/pulls/5").respond(404, json={"message": "Not Found"})
        assert app.get_pull(REPO, 5) is None


def test_team_member_active_and_missing(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        base = f"{API}/orgs/o/teams/core/memberships"
        mock.get(f"{base}/alice").respond(200, json={"state": "active"})
        mock.get(f"{base}/bob").respond(200, json={"state": "pending"})
        mock.get(f"{base}/carol").respond(404)
        mock.get(f"{API}/orgs/o/installation").respond(200, json={"id": 7})
        assert app.is_team_member("o", "core", "alice") is True
        assert app.is_team_member("o", "core", "bob") is False
        assert app.is_team_member("o", "core", "carol") is False


def test_retry_on_502_then_success(app, clock, sleeps):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.get(f"{API}/repos/{REPO}/pulls/5")
        route.side_effect = [httpx.Response(502), httpx.Response(502), httpx.Response(200, json={"number": 5})]
        assert app.get_pull(REPO, 5) == {"number": 5}
        assert sleeps == [1, 2]


def test_retry_gives_up(app, clock, sleeps):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        mock.get(f"{API}/repos/{REPO}/pulls/5").respond(503)
        with pytest.raises(GitHubError) as e:
            app.get_pull(REPO, 5)
        assert e.value.status == 503 and sleeps == [1, 2, 4]


def test_no_retry_on_403(app, clock, sleeps):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.get(f"{API}/repos/{REPO}/pulls/5").respond(403, json={"message": "nope"})
        with pytest.raises(GitHubError) as e:
            app.get_pull(REPO, 5)
        assert e.value.status == 403 and route.call_count == 1 and sleeps == []


def test_create_review_not_retried_on_502(app, clock, sleeps):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.post(f"{API}/repos/{REPO}/pulls/5/reviews").respond(502)
        with pytest.raises(GitHubError):
            app.create_review(REPO, 5, "abc", "body", [])
        assert route.call_count == 1


def test_create_review_retried_on_connect_error(app, clock, sleeps):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.post(f"{API}/repos/{REPO}/pulls/5/reviews")
        route.side_effect = [httpx.ConnectError("down"), httpx.Response(200, json={"id": 1})]
        assert app.create_review(REPO, 5, "abc", "body", [])["id"] == 1


def test_create_review_422_raises_unprocessable(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        mock.post(f"{API}/repos/{REPO}/pulls/5/reviews").respond(422, json={"message": "Line could not be resolved"})
        with pytest.raises(Unprocessable) as e:
            app.create_review(REPO, 5, "abc", "body", [{"path": "a", "line": 1, "side": "RIGHT", "body": "x"}])
        assert e.value.status == 422 and "Line could not be resolved" in str(e.value)


def test_create_review_sends_comment_event(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        route = mock.post(f"{API}/repos/{REPO}/pulls/5/reviews").respond(200, json={"id": 1, "html_url": "u"})
        comments = [{"path": "a", "line": 1, "side": "RIGHT", "body": "x"}]
        assert app.create_review(REPO, 5, "abc", "body", comments)["html_url"] == "u"
        sent = json.loads(route.calls.last.request.content)
        assert sent == {"commit_id": "abc", "body": "body", "event": "COMMENT", "comments": comments}


def test_reactions_and_comment(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        add = mock.post(f"{API}/repos/{REPO}/issues/comments/9/reactions").respond(201, json={"id": 77})
        delete = mock.delete(f"{API}/repos/{REPO}/issues/comments/9/reactions/77").respond(204)
        post = mock.post(f"{API}/repos/{REPO}/issues/5/comments").respond(201, json={"id": 1})
        assert app.add_reaction(REPO, 9, "eyes") == 77
        app.delete_reaction(REPO, 9, 77)
        app.create_issue_comment(REPO, 5, "hi")
        assert json.loads(add.calls.last.request.content) == {"content": "eyes"}
        assert delete.call_count == 1 and json.loads(post.calls.last.request.content) == {"body": "hi"}


def test_token_not_in_error_message(app, clock):
    with respx.mock(assert_all_called=False) as mock:
        token_routes(mock, clock)
        mock.get(f"{API}/repos/{REPO}/pulls/5").respond(500, text="tok")
        with pytest.raises(GitHubError) as e:
            app.get_pull(REPO, 5)
        assert "token tok" not in str(e.value)


def test_fake_has_the_same_methods():
    import inspect
    from fakes import FakeGitHub
    public = {n for n, m in inspect.getmembers(GitHubApp, inspect.isfunction) if not n.startswith("_")} - {"app_jwt"}
    for name in public:
        real = inspect.signature(getattr(GitHubApp, name))
        fake = inspect.signature(getattr(FakeGitHub, name))
        assert list(real.parameters) == list(fake.parameters), name


def test_fake_rejects_inline_once():
    from fakes import FakeGitHub
    gh = FakeGitHub(reject_inline_once=True)
    c = [{"path": "a", "line": 1, "side": "RIGHT", "body": "x"}]
    with pytest.raises(Unprocessable):
        gh.create_review(REPO, 5, "abc", "b", c)
    assert gh.create_review(REPO, 5, "abc", "b", c)["html_url"]
