from __future__ import annotations

import json
import logging
import unittest
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from aiohttp.test_utils import AioHTTPTestCase
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from homelab.github_pr_review import (
    FORCED_REVIEW_EVENT,
    TOKEN_REFRESH_SKEW_SECONDS,
    GitHubAPIError,
    GitHubAppReviewer,
    GitHubHttpResponse,
    ReviewRejected,
    SecondEyeSettings,
    decode_jwt_payload,
    mint_app_jwt,
    normalize_private_key,
    parse_github_timestamp,
    validate_pr_review_payload,
)
from homelab.pebble import SecretRedactingFilter
from homelab.server import Config, create_app

TOKEN = "github-review-test-token"
APP_ID = "123456"
ALLOWED_REPO = "feocco/homelab-functions"
COMMIT_SHA = "4b8f1c2e9a0d7f3b6c5e1a2d9f0b8c7a6e5d4c3b"
INSTALLATION_ID = 9001
INSTALLATION_TOKEN = "ghs_test_installation_token_value"
REVIEW_BODY = "No issues found."


def generate_private_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


PRIVATE_PEM = generate_private_pem()


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeGitHubHttp:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.installation_token = INSTALLATION_TOKEN
        self.token_expires_at = "2023-11-29T21:00:00Z"
        self.pull_author = "second-eye-user"
        self.review_id = 555
        self.fail_paths: dict[str, GitHubHttpResponse] = {}

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> GitHubHttpResponse:
        authorization = headers.get("Authorization", "")
        self.calls.append(
            {
                "method": method,
                "url": url,
                "authorization_scheme": authorization.split(" ", 1)[0] if authorization else "",
                "has_authorization": authorization.startswith("Bearer "),
                "authorization_length": len(authorization),
                "json": json.loads(json.dumps(json_body)) if json_body is not None else None,
                "accept": headers.get("Accept"),
            }
        )
        path = url.split("api.github.com", 1)[-1]
        if path in self.fail_paths:
            return self.fail_paths[path]
        if method == "GET" and path.endswith("/installation"):
            return GitHubHttpResponse(200, {"id": INSTALLATION_ID})
        if method == "POST" and path.endswith("/access_tokens"):
            return GitHubHttpResponse(
                201,
                {"token": self.installation_token, "expires_at": self.token_expires_at},
            )
        if method == "GET" and "/pulls/" in path and not path.endswith("/reviews"):
            return GitHubHttpResponse(200, {"user": {"login": self.pull_author}})
        if method == "POST" and path.endswith("/reviews"):
            return GitHubHttpResponse(
                200,
                {
                    "id": self.review_id,
                    "html_url": "https://github.com/feocco/homelab-functions/pull/29#pullrequestreview-555",
                    "event": json_body.get("event") if isinstance(json_body, dict) else None,
                },
            )
        raise AssertionError(f"unexpected GitHub request {method} {url}")


def reviewer_for(
    http: FakeGitHubHttp, clock: FakeClock | None = None, **overrides: Any
) -> GitHubAppReviewer:
    values = {
        "app_id": APP_ID,
        "private_key": PRIVATE_PEM,
        "allowlist": frozenset({ALLOWED_REPO}),
        "timeout_seconds": 5,
    }
    values.update(overrides)
    return GitHubAppReviewer(SecondEyeSettings(**values), http=http, clock=clock or FakeClock())


def review_payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "repo": ALLOWED_REPO,
        "pr": 29,
        "commit_sha": COMMIT_SHA,
        "body": REVIEW_BODY,
        "comments": [
            {
                "path": "homelab/server.py",
                "line": 80,
                "side": "RIGHT",
                "body": "Return 401 when the proxy header is missing.",
            }
        ],
    }
    payload.update(overrides)
    return payload


class JwtAndValidationTests(unittest.TestCase):
    def test_normalizes_literal_newlines_in_pem(self) -> None:
        collapsed = PRIVATE_PEM.replace("\n", "\\n")
        self.assertNotIn("\n", collapsed)
        self.assertEqual(normalize_private_key(collapsed), PRIVATE_PEM.strip())

    def test_mints_rs256_jwt_with_expected_claims(self) -> None:
        now = 1_700_000_000.0
        token = mint_app_jwt(APP_ID, PRIVATE_PEM, now=now)
        payload = decode_jwt_payload(token)
        self.assertEqual(payload["iss"], APP_ID)
        self.assertEqual(payload["iat"], int(now) - 30)
        self.assertEqual(payload["exp"], int(now) + 540)
        header_body, signature = token.rsplit(".", 1)
        loaded = serialization.load_pem_private_key(PRIVATE_PEM.encode(), password=None)
        assert isinstance(loaded, rsa.RSAPrivateKey)
        loaded.public_key().verify(
            _padding_signature(signature),
            header_body.encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_rejects_invalid_repo_and_event_is_not_a_field(self) -> None:
        with self.assertRaises(ReviewRejected) as caught:
            validate_pr_review_payload(
                {"repo": "not a repo", "pr": 1, "commit_sha": "abc", "body": "x"}
            )
        self.assertEqual(caught.exception.field, "repo")
        parsed = validate_pr_review_payload(
            review_payload(event="APPROVE", comments=[{"path": "a.py", "line": 1, "body": "note"}])
        )
        self.assertEqual(parsed.comments[0].side, "RIGHT")


def _padding_signature(segment: str) -> bytes:
    import base64

    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


class ReviewerTests(unittest.IsolatedAsyncioTestCase):
    async def test_forces_event_to_comment_and_scopes_the_token(self) -> None:
        http = FakeGitHubHttp()
        result = await reviewer_for(http).post_review(validate_pr_review_payload(review_payload()))
        self.assertEqual(result["event"], FORCED_REVIEW_EVENT)
        self.assertEqual(result["status"], "commented")
        self.assertEqual(result["review_id"], 555)
        access = next(call for call in http.calls if call["url"].endswith("/access_tokens"))
        self.assertEqual(access["json"], {"repositories": ["homelab-functions"]})
        posted = next(call for call in http.calls if call["url"].endswith("/reviews"))
        self.assertEqual(posted["json"]["event"], "COMMENT")
        self.assertEqual(posted["json"]["commit_id"], COMMIT_SHA)
        self.assertEqual(posted["json"]["body"], REVIEW_BODY)
        self.assertEqual(posted["json"]["comments"][0]["path"], "homelab/server.py")
        self.assertNotIn(INSTALLATION_TOKEN, json.dumps(result))

    async def test_inbound_approve_event_cannot_change_the_github_event(self) -> None:
        http = FakeGitHubHttp()
        payload = review_payload()
        payload["event"] = "APPROVE"
        await reviewer_for(http).post_review(validate_pr_review_payload(payload))
        posted = next(call for call in http.calls if call["url"].endswith("/reviews"))
        self.assertEqual(posted["json"]["event"], "COMMENT")
        self.assertNotIn("APPROVE", json.dumps(posted["json"]))

        http = FakeGitHubHttp()
        payload["event"] = "REQUEST_CHANGES"
        await reviewer_for(http).post_review(validate_pr_review_payload(payload))
        posted = next(call for call in http.calls if call["url"].endswith("/reviews"))
        self.assertEqual(posted["json"]["event"], "COMMENT")

    async def test_rejects_repo_outside_allowlist_without_calling_github(self) -> None:
        http = FakeGitHubHttp()
        with self.assertRaises(ReviewRejected) as caught:
            await reviewer_for(http).post_review(
                validate_pr_review_payload(review_payload(repo="octocat/Hello-World"))
            )
        self.assertEqual(caught.exception.code, "repo_not_allowed")
        self.assertEqual(caught.exception.status, HTTPStatus.FORBIDDEN)
        self.assertEqual(http.calls, [])

    async def test_skips_bot_authored_pull_requests(self) -> None:
        http = FakeGitHubHttp()
        http.pull_author = "renovate[bot]"
        with self.assertRaises(ReviewRejected) as caught:
            await reviewer_for(http).post_review(validate_pr_review_payload(review_payload()))
        self.assertEqual(caught.exception.code, "bot_authored_pr")
        self.assertEqual(caught.exception.status, HTTPStatus.CONFLICT)
        self.assertFalse(any(call["url"].endswith("/reviews") for call in http.calls))

        http = FakeGitHubHttp()
        http.pull_author = "dependabot[bot]"
        with self.assertRaises(ReviewRejected) as caught:
            await reviewer_for(http).post_review(validate_pr_review_payload(review_payload()))
        self.assertEqual(caught.exception.code, "bot_authored_pr")

    async def test_unconfigured_app_fails_closed_without_network(self) -> None:
        http = FakeGitHubHttp()
        with self.assertRaises(ReviewRejected) as caught:
            await reviewer_for(http, app_id="", private_key="").post_review(
                validate_pr_review_payload(review_payload())
            )
        self.assertEqual(caught.exception.code, "second_eye_app_not_configured")
        self.assertEqual(caught.exception.status, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(http.calls, [])

        http = FakeGitHubHttp()
        with self.assertRaises(ReviewRejected) as caught:
            await reviewer_for(http, private_key="").post_review(
                validate_pr_review_payload(review_payload())
            )
        self.assertEqual(caught.exception.code, "second_eye_app_not_configured")
        self.assertEqual(http.calls, [])

    async def test_caches_installation_token_until_near_expiry(self) -> None:
        http = FakeGitHubHttp()
        clock = FakeClock()
        expires_at = parse_github_timestamp(http.token_expires_at, now=0)
        clock.now = expires_at - TOKEN_REFRESH_SKEW_SECONDS - 120
        client = reviewer_for(http, clock)
        await client.post_review(validate_pr_review_payload(review_payload(comments=None)))
        await client.post_review(
            validate_pr_review_payload(review_payload(comments=None, body="Second look."))
        )
        token_calls = [call for call in http.calls if call["url"].endswith("/access_tokens")]
        install_calls = [call for call in http.calls if call["url"].endswith("/installation")]
        review_calls = [call for call in http.calls if call["url"].endswith("/reviews")]
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(len(install_calls), 1)
        self.assertEqual(len(review_calls), 2)

        clock.advance(121)
        await client.post_review(
            validate_pr_review_payload(review_payload(comments=None, body="After expiry."))
        )
        token_calls = [call for call in http.calls if call["url"].endswith("/access_tokens")]
        self.assertEqual(len(token_calls), 2)
        self.assertEqual(len([call for call in http.calls if call["url"].endswith("/reviews")]), 3)

    async def test_github_errors_do_not_include_tokens(self) -> None:
        http = FakeGitHubHttp()
        http.fail_paths["/repos/feocco/homelab-functions/installation"] = GitHubHttpResponse(
            401,
            {"message": f"bad {INSTALLATION_TOKEN}"},
        )
        with self.assertRaises(GitHubAPIError) as caught:
            await reviewer_for(http).post_review(validate_pr_review_payload(review_payload()))
        self.assertNotIn(INSTALLATION_TOKEN, str(caught.exception))
        self.assertEqual(caught.exception.status, HTTPStatus.BAD_GATEWAY)


class SecretRedactionTests(unittest.TestCase):
    def test_filter_redacts_private_key_and_bearer_tokens(self) -> None:
        redactor = SecretRedactingFilter((PRIVATE_PEM, INSTALLATION_TOKEN))
        record = logging.LogRecord(
            "homelab-functions",
            logging.INFO,
            __file__,
            1,
            "key=%s Authorization: Bearer %s",
            (PRIVATE_PEM, INSTALLATION_TOKEN),
            None,
        )
        self.assertTrue(redactor.filter(record))
        rendered = record.getMessage()
        self.assertNotIn(PRIVATE_PEM, rendered)
        self.assertNotIn(INSTALLATION_TOKEN, rendered)
        self.assertIn("[redacted]", rendered)


def make_config(tmp: Path, **overrides: Any) -> Config:
    values = {
        "ha_url": "https://example.ui.nabu.casa",
        "ha_long_lived_token": "ha-long-lived-token",
        "ha_notify_joe_service": "notify.mobile_app_pixel",
        "ha_notify_jess_service": "notify.mobile_app_jess",
        "homelab_functions_token": TOKEN,
        "notification_ledger_path": str(tmp / "notifications.sqlite3"),
        "notification_action_recorder_enabled": False,
        "homelab_catalog_path": str(tmp / "catalog.json"),
        "homelab_smoke_signal_targets_path": str(tmp / "targets.json"),
        "second_eye_app_id": APP_ID,
        "second_eye_app_private_key": PRIVATE_PEM,
        "second_eye_repo_allowlist": ALLOWED_REPO,
    }
    values.update(overrides)
    for name in ("catalog.json", "targets.json"):
        path = tmp / name
        if not path.exists():
            path.write_text("{}", encoding="utf-8")
    return Config(**values)


class RouteTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = TemporaryDirectory()
        self.http = FakeGitHubHttp()
        self.clock = FakeClock()
        app = create_app(
            make_config(Path(self.tmp.name)),
            github_reviewer=reviewer_for(self.http, self.clock),
        )
        return app

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.tmp.cleanup()

    async def test_unauthenticated_request_is_rejected(self) -> None:
        response = await self.client.post("/v1/github/pr-review", json=review_payload())
        self.assertEqual(response.status, 401)
        self.assertEqual(self.http.calls, [])

    async def test_posts_comment_review_through_the_route(self) -> None:
        response = await self.client.post(
            "/v1/github/pr-review",
            json=review_payload(event="APPROVE"),
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(payload["review_id"], 555)
        posted = next(call for call in self.http.calls if call["url"].endswith("/reviews"))
        self.assertEqual(posted["json"]["event"], "COMMENT")

    async def test_route_returns_503_when_unconfigured(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        with TemporaryDirectory() as tmp:
            unconfigured = create_app(
                make_config(Path(tmp), second_eye_app_id="", second_eye_app_private_key="")
            )
            async with TestClient(TestServer(unconfigured)) as client:
                response = await client.post(
                    "/v1/github/pr-review",
                    json=review_payload(),
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
                body = await response.json()
        self.assertEqual(response.status, 503)
        self.assertEqual(body["error"]["code"], "second_eye_app_not_configured")
        self.assertEqual(body["error"]["message"], "GitHub App is not configured")

    async def test_route_rejects_allowlist_and_bot_authors(self) -> None:
        response = await self.client.post(
            "/v1/github/pr-review",
            json=review_payload(repo="octocat/Spoon-Knife"),
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        body = await response.json()
        self.assertEqual(response.status, 403)
        self.assertEqual(body["error"]["code"], "repo_not_allowed")

        self.http.pull_author = "github-actions[bot]"
        response = await self.client.post(
            "/v1/github/pr-review",
            json=review_payload(),
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        body = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(body["error"]["code"], "bot_authored_pr")
