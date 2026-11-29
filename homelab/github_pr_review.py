"""Post a GitHub pull request review as a GitHub App, never as a user.

The broker mints an app JWT from the configured private key, exchanges it for
an installation token scoped to one allowlisted repository, and submits one
review whose event is always COMMENT. Callers cannot approve or request
changes through this path. The key and tokens are never written to logs.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import Any, Protocol
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout

LOGGER = logging.getLogger("homelab-functions")

GITHUB_API_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
USER_AGENT = "homelab-functions"
JWT_IAT_SKEW_SECONDS = 30
JWT_LIFETIME_SECONDS = 540
TOKEN_REFRESH_SKEW_SECONDS = 60
REPO_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
BOT_LOGIN_SUFFIX = "[bot]"
ALLOWED_SIDES = frozenset({"LEFT", "RIGHT"})
FORCED_REVIEW_EVENT = "COMMENT"

APP_ID_ENV = "SECOND_EYE_APP_ID"
PRIVATE_KEY_ENV = "SECOND_EYE_APP_PRIVATE_KEY"
ALLOWLIST_ENV = "SECOND_EYE_REPO_ALLOWLIST"

Clock = Callable[[], float]


class ReviewRejected(ValueError):
    """A review request that should not be sent to GitHub."""

    def __init__(
        self,
        message: str,
        *,
        status: HTTPStatus,
        code: str,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field


class GitHubAPIError(RuntimeError):
    """GitHub returned an error or the request timed out."""

    def __init__(
        self,
        message: str,
        *,
        status: HTTPStatus = HTTPStatus.BAD_GATEWAY,
        code: str = "github_request_failed",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class InlineComment:
    path: str
    line: int
    side: str
    body: str


@dataclass(frozen=True)
class PullRequestReviewRequest:
    repo: str
    pr: int
    commit_sha: str
    body: str
    comments: tuple[InlineComment, ...]


class PullRequestReviewPoster(Protocol):
    async def post_review(self, review: PullRequestReviewRequest) -> dict[str, Any]:
        """Post one COMMENT review and return the broker response."""
        ...


@dataclass(frozen=True)
class SecondEyeSettings:
    app_id: str = ""
    private_key: str = ""
    allowlist: frozenset[str] = frozenset()
    api_url: str = GITHUB_API_URL
    timeout_seconds: float = 10

    @classmethod
    def from_config(cls, config: Any) -> SecondEyeSettings:
        return cls(
            app_id=str(getattr(config, "second_eye_app_id", "") or "").strip(),
            private_key=normalize_private_key(
                str(getattr(config, "second_eye_app_private_key", "") or "")
            ),
            allowlist=parse_allowlist(str(getattr(config, "second_eye_repo_allowlist", "") or "")),
            timeout_seconds=float(getattr(config, "request_timeout_seconds", 10)),
        )

    def is_configured(self) -> bool:
        return bool(self.app_id and self.private_key)


@dataclass(frozen=True)
class GitHubHttpResponse:
    status: int
    body: Any


class GitHubHttp(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> GitHubHttpResponse:
        """Send one GitHub HTTP request. Implementations must not log headers or bodies."""
        ...


@dataclass
class _CachedToken:
    repo: str
    token: str
    expires_at: float


def normalize_private_key(value: str) -> str:
    """Accept PEM text with either real newlines or literal \\n sequences."""

    stripped = value.strip()
    if not stripped:
        return ""
    if "\\n" in stripped and "\n" not in stripped:
        stripped = stripped.replace("\\n", "\n")
    return stripped.strip()


def parse_allowlist(raw: str) -> frozenset[str]:
    parts = raw.replace("\n", ",").split(",")
    return frozenset(part.strip().lower() for part in parts if part.strip())


def repo_allowed(repo: str, allowlist: frozenset[str]) -> bool:
    return normalize_repo(repo) in allowlist


def normalize_repo(repo: str) -> str:
    return repo.strip().lower()


def is_bot_login(login: str) -> bool:
    return login.strip().lower().endswith(BOT_LOGIN_SUFFIX)


def validate_pr_review_payload(payload: Any) -> PullRequestReviewRequest:
    if not isinstance(payload, dict):
        raise ReviewRejected(
            "Request body must be a JSON object",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
        )

    repo = _required_string(payload, "repo")
    if not REPO_RE.fullmatch(repo):
        raise ReviewRejected(
            "repo must be in owner/name form",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field="repo",
        )
    pr = _required_positive_int(payload, "pr")
    commit_sha = _required_string(payload, "commit_sha")
    body = _required_string(payload, "body")
    comments = _optional_comments(payload.get("comments"))
    return PullRequestReviewRequest(
        repo=repo,
        pr=pr,
        commit_sha=commit_sha,
        body=body,
        comments=comments,
    )


def _required_string(payload: dict[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ReviewRejected(
            f"{field} must be a non-empty string",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field=field,
        )
    return value.strip()


def _required_positive_int(payload: dict[str, Any], field: str) -> int:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ReviewRejected(
            f"{field} must be a positive integer",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field=field,
        )
    return value


def _optional_comments(value: Any) -> tuple[InlineComment, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ReviewRejected(
            "comments must be an array",
            status=HTTPStatus.BAD_REQUEST,
            code="invalid_request",
            field="comments",
        )
    comments: list[InlineComment] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ReviewRejected(
                f"comments[{index}] must be an object",
                status=HTTPStatus.BAD_REQUEST,
                code="invalid_request",
                field="comments",
            )
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ReviewRejected(
                f"comments[{index}].path must be a non-empty string",
                status=HTTPStatus.BAD_REQUEST,
                code="invalid_request",
                field="comments",
            )
        line = item.get("line")
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            raise ReviewRejected(
                f"comments[{index}].line must be a positive integer",
                status=HTTPStatus.BAD_REQUEST,
                code="invalid_request",
                field="comments",
            )
        side = item.get("side", "RIGHT")
        if not isinstance(side, str) or side not in ALLOWED_SIDES:
            raise ReviewRejected(
                f"comments[{index}].side must be LEFT or RIGHT",
                status=HTTPStatus.BAD_REQUEST,
                code="invalid_request",
                field="comments",
            )
        body = item.get("body")
        if not isinstance(body, str) or not body.strip():
            raise ReviewRejected(
                f"comments[{index}].body must be a non-empty string",
                status=HTTPStatus.BAD_REQUEST,
                code="invalid_request",
                field="comments",
            )
        comments.append(InlineComment(path=path.strip(), line=line, side=side, body=body))
    return tuple(comments)


def mint_app_jwt(app_id: str, private_key_pem: str, *, now: float) -> str:
    """Return a short-lived RS256 JWT for the GitHub App, never logged by this function."""

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    issued_at = int(now) - JWT_IAT_SKEW_SECONDS
    expires_at = int(now) + JWT_LIFETIME_SECONDS
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps(
            {"iat": issued_at, "exp": expires_at, "iss": app_id}, separators=(",", ":")
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode()
    try:
        loaded = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    except ValueError as exc:
        raise ReviewRejected(
            "GitHub App is not configured",
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            code="second_eye_app_not_configured",
        ) from exc
    if not isinstance(loaded, rsa.RSAPrivateKey):
        raise ReviewRejected(
            "GitHub App is not configured",
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            code="second_eye_app_not_configured",
        )
    signature = loaded.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying it. For tests only."""

    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("JWT must have three parts")
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))


def parse_github_timestamp(value: str, *, now: float) -> float:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError) as exc:
            raise GitHubAPIError("GitHub token expiry was not a timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


class AiohttpGitHubHttp:
    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> GitHubHttpResponse:
        timeout = ClientTimeout(total=self.timeout_seconds)
        try:
            async with (
                ClientSession(timeout=timeout) as session,
                session.request(method, url, headers=headers, json=json_body) as response,
            ):
                if response.status == 204:
                    body: Any = None
                else:
                    try:
                        body = await response.json()
                    except (ClientError, ValueError):
                        body = {"message": "GitHub returned a non-JSON response"}
                return GitHubHttpResponse(status=response.status, body=body)
        except TimeoutError as exc:
            raise GitHubAPIError(
                "Timed out calling GitHub",
                status=HTTPStatus.GATEWAY_TIMEOUT,
                code="github_timeout",
            ) from exc
        except ClientError as exc:
            raise GitHubAPIError("GitHub request failed") from exc


class GitHubAppReviewer:
    """Mint installation tokens and post COMMENT reviews for one GitHub App."""

    def __init__(
        self,
        settings: SecondEyeSettings,
        *,
        http: GitHubHttp | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.http = http or AiohttpGitHubHttp(settings.timeout_seconds)
        self.clock = clock or time.time
        self._token_cache: _CachedToken | None = None
        self._installation_ids: dict[str, int] = {}

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        http: GitHubHttp | None = None,
        clock: Clock | None = None,
    ) -> GitHubAppReviewer:
        return cls(SecondEyeSettings.from_config(config), http=http, clock=clock)

    async def post_review(self, review: PullRequestReviewRequest) -> dict[str, Any]:
        if not self.settings.is_configured():
            raise ReviewRejected(
                "GitHub App is not configured",
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                code="second_eye_app_not_configured",
            )
        if not repo_allowed(review.repo, self.settings.allowlist):
            raise ReviewRejected(
                "Repository is not on the allowlist",
                status=HTTPStatus.FORBIDDEN,
                code="repo_not_allowed",
                field="repo",
            )

        token = await self._installation_token(review.repo)
        owner, name = _split_repo(review.repo)
        pull = await self._github_json(
            "GET",
            f"/repos/{quote(owner)}/{quote(name)}/pulls/{review.pr}",
            token=token,
        )
        login = _author_login(pull)
        if is_bot_login(login):
            raise ReviewRejected(
                "Pull request is authored by a bot",
                status=HTTPStatus.CONFLICT,
                code="bot_authored_pr",
                field="pr",
            )

        payload: dict[str, Any] = {
            "commit_id": review.commit_sha,
            "body": review.body,
            "event": FORCED_REVIEW_EVENT,
        }
        if review.comments:
            payload["comments"] = [
                {
                    "path": comment.path,
                    "line": comment.line,
                    "side": comment.side,
                    "body": comment.body,
                }
                for comment in review.comments
            ]
        result = await self._github_json(
            "POST",
            f"/repos/{quote(owner)}/{quote(name)}/pulls/{review.pr}/reviews",
            token=token,
            json_body=payload,
        )
        review_id = result.get("id") if isinstance(result, dict) else None
        html_url = result.get("html_url") if isinstance(result, dict) else None
        LOGGER.info(
            "posted github review repo=%s pr=%s event=%s review_id=%s",
            normalize_repo(review.repo),
            review.pr,
            FORCED_REVIEW_EVENT,
            review_id,
        )
        return {
            "status": "commented",
            "event": FORCED_REVIEW_EVENT,
            "repo": review.repo,
            "pr": review.pr,
            "commit_sha": review.commit_sha,
            "review_id": review_id,
            "html_url": html_url,
        }

    async def _installation_token(self, repo: str) -> str:
        cached = self._token_cache
        now = self.clock()
        if cached is not None and cached.repo == normalize_repo(repo) and now < cached.expires_at:
            return cached.token

        installation_id = await self._installation_id(repo)
        _owner, name = _split_repo(repo)
        body = await self._github_json(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            jwt=True,
            json_body={"repositories": [name]},
        )
        token = body.get("token") if isinstance(body, dict) else None
        expires_at_raw = body.get("expires_at") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise GitHubAPIError("GitHub did not return an installation token")
        if not isinstance(expires_at_raw, str) or not expires_at_raw:
            raise GitHubAPIError("GitHub did not return a token expiry")
        expires_at = parse_github_timestamp(expires_at_raw, now=now) - TOKEN_REFRESH_SKEW_SECONDS
        self._token_cache = _CachedToken(
            repo=normalize_repo(repo),
            token=token,
            expires_at=expires_at,
        )
        return token

    async def _installation_id(self, repo: str) -> int:
        key = normalize_repo(repo)
        cached = self._installation_ids.get(key)
        if cached is not None:
            return cached
        owner, name = _split_repo(repo)
        body = await self._github_json(
            "GET",
            f"/repos/{quote(owner)}/{quote(name)}/installation",
            jwt=True,
        )
        installation_id = body.get("id") if isinstance(body, dict) else None
        if not isinstance(installation_id, int):
            raise GitHubAPIError("GitHub did not return an installation id")
        self._installation_ids[key] = installation_id
        return installation_id

    async def _github_json(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        jwt: bool = False,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if jwt:
            headers["Authorization"] = "Bearer " + mint_app_jwt(
                self.settings.app_id, self.settings.private_key, now=self.clock()
            )
        elif token is not None:
            headers["Authorization"] = "Bearer " + token
        url = self.settings.api_url.rstrip("/") + path
        response = await self.http.request(method, url, headers=headers, json_body=json_body)
        if response.status >= 400:
            message = _github_error_message(response.body, response.status)
            status = (
                HTTPStatus.GATEWAY_TIMEOUT if response.status == 504 else HTTPStatus.BAD_GATEWAY
            )
            raise GitHubAPIError(message, status=status)
        return response.body


def _split_repo(repo: str) -> tuple[str, str]:
    owner, name = repo.split("/", 1)
    return owner, name


def _author_login(pull: Any) -> str:
    if not isinstance(pull, dict):
        return ""
    user = pull.get("user")
    if not isinstance(user, dict):
        return ""
    login = user.get("login")
    return login if isinstance(login, str) else ""


def _github_error_message(_body: Any, status: int) -> str:
    return f"GitHub request failed ({status})"
