from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from guardette import Guardette
from guardette.constants import PROXY_ERROR_HEADER, PROXY_HOST_HEADER
from guardette.datastructures import ProxyRequest, ProxyResponse
from guardette.exceptions import GuardetteException

app = FastAPI()

guardette = Guardette(policy_path="tests/test_policy.yml")
guardette.to_fastapi(app)

client = TestClient(app)

test_client_secret = "test"  # noqa: S105


async def get_secret(key, *args, **kwargs):
    return "test"


@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_yc(mock_get):
    response = client.get(
        "/v0/item/8863.json",
        headers={
            PROXY_HOST_HEADER: "hacker-news.firebaseio.com",
            "Authorization": test_client_secret,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["title"] == guardette.config.REDACT_TOKEN


def test_proxy_drops_accept_encoding_before_upstream():
    upstream_response = httpx.Response(status_code=200, json={"title": "example"})

    with (
        patch("httpx.AsyncClient.get", return_value=upstream_response) as upstream_get,
        patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret),
    ):
        response = client.get(
            "/v0/item/8863.json",
            headers={
                PROXY_HOST_HEADER: "hacker-news.firebaseio.com",
                "Authorization": test_client_secret,
                "Accept-Encoding": "br",
            },
        )

    assert response.status_code == 200, response.text
    forwarded_headers = upstream_get.call_args.kwargs["headers"]
    assert forwarded_headers.get("accept-encoding") is None


@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=GuardetteException("Secret retrieval failed"))
def test_internal_error(mock_get):
    response = client.get(
        "/some/path",
        headers={
            PROXY_HOST_HEADER: "example.com",
            "Authorization": test_client_secret,
        },
    )
    assert response.status_code == 500
    assert response.json()["error"]["source"] == "proxy"
    assert response.headers.get(PROXY_ERROR_HEADER) == "proxy"


def mock_http_bin_match(*args, **kwargs):
    return {
        "target": {"host": "httpbin.org"},
        "rule": {"actions": []},
        "path_params": {},
    }


def mock_transform_404_request(*args, **kwargs):
    return ProxyRequest(
        url="https://httpbin.org/status/404",
        headers={},
        json_data=None,
    )


def mock_transform_404_response(*args, **kwargs):
    return ProxyResponse(
        status_code=404,
        headers={},
        json_data={"detail": "Not Found"},
    )


@patch("guardette.matching.Matcher.match", return_value=mock_http_bin_match())
@patch("guardette.proxy.ProxyTransformer.transform_request", return_value=mock_transform_404_request())
@patch("guardette.proxy.ProxyTransformer.transform_response", return_value=mock_transform_404_response())
@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_proxied_error(mock_match, mock_transform_request, mock_transform_response, mock_get):
    response = client.get(
        "/some/nonexistent/path",
        headers={
            PROXY_HOST_HEADER: "httpbin.org",
            "Authorization": test_client_secret,
        },
    )
    # httpbin.org/status/404 returns an empty body, so the upstream status is passed through as an upstream error.
    assert response.status_code == 404
    assert response.json()["error"]["source"] == "upstream"
    assert response.headers.get(PROXY_ERROR_HEADER) == "upstream"


@patch("httpx.AsyncClient.get", side_effect=httpx.TimeoutException("Request timed out"))
@patch("guardette.matching.Matcher.match", return_value=mock_http_bin_match())
@patch("guardette.proxy.ProxyTransformer.transform_request", return_value=mock_transform_404_request())
@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_proxy_timeout(mock_get, mock_match, mock_transform_request, mock_secrets_get):
    response = client.get(
        "/some/path",
        headers={
            PROXY_HOST_HEADER: "httpbin.org",
            "Authorization": test_client_secret,
        },
    )
    assert response.status_code == 504, response.text
    assert response.json()["error"]["message"] == "Gateway Timeout"
    assert response.json()["error"]["source"] == "proxy"
    assert "details" not in response.json()["error"]
    assert response.headers.get(PROXY_ERROR_HEADER) == "proxy"


@patch("httpx.AsyncClient.get", side_effect=httpx.ConnectError("connection refused by 10.0.0.5"))
@patch("guardette.matching.Matcher.match", return_value=mock_http_bin_match())
@patch("guardette.proxy.ProxyTransformer.transform_request", return_value=mock_transform_404_request())
@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_upstream_connection_error_returns_bad_gateway(mock_get, mock_match, mock_transform_request, mock_secrets_get):
    response = client.get(
        "/some/path",
        headers={
            PROXY_HOST_HEADER: "httpbin.org",
            "Authorization": test_client_secret,
        },
    )
    assert response.status_code == 502, response.text
    assert response.json()["error"]["message"] == "Bad Gateway"
    assert response.json()["error"]["source"] == "proxy"
    assert "10.0.0.5" not in response.text
    assert response.headers.get(PROXY_ERROR_HEADER) == "proxy"


@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_meta_route(mock_get):
    assert guardette.config.GUARDETTE_META_ENABLED is True

    response = client.get("/_guardette/meta", headers={"Authorization": test_client_secret})
    assert response.status_code == 200, response.text
    data = response.json()

    # Verify that the response contains the expected keys
    assert "version" in data, "Response should contain 'version'"
    assert "policy" in data, "Response should contain 'policy'"


@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_meta_route_can_be_disabled(mock_get):
    with (
        patch.object(guardette.config, "GUARDETTE_META_ENABLED", False),
        patch("httpx.AsyncClient.get") as upstream_get,
    ):
        response = client.get("/_guardette/meta", headers={"Authorization": test_client_secret})

    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Not Found"
    assert "policy" not in response.text
    upstream_get.assert_not_called()


@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_meta_route_requires_auth(mock_get):
    response = client.get("/_guardette/meta")
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Unauthorized"
    assert response.headers.get(PROXY_ERROR_HEADER) == "proxy"


def mock_html_response():
    return httpx.Response(
        status_code=200,
        headers={"content-type": "text/html"},
        content=b"<html><body>Error</body></html>",
    )


@patch("httpx.AsyncClient.get", return_value=mock_html_response())
@patch("guardette.matching.Matcher.match", return_value=mock_http_bin_match())
@patch("guardette.proxy.ProxyTransformer.transform_request", return_value=mock_transform_404_request())
@patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret)
def test_non_json_upstream_response_is_blocked(mock_get, mock_match, mock_transform_request, mock_secrets_get):
    response = client.get(
        "/some/path",
        headers={
            PROXY_HOST_HEADER: "httpbin.org",
            "Authorization": test_client_secret,
        },
    )
    assert response.status_code == 500
    assert response.json()["error"]["source"] == "proxy"
    assert response.headers.get(PROXY_ERROR_HEADER) == "proxy"


def _get_through_hacker_news_route(upstream_response: httpx.Response):
    with (
        patch("httpx.AsyncClient.get", return_value=upstream_response),
        patch("guardette.secrets.ConfigSecretsManager.get", side_effect=get_secret),
    ):
        return client.get(
            "/v0/item/8863.json",
            headers={
                PROXY_HOST_HEADER: "hacker-news.firebaseio.com",
                "Authorization": test_client_secret,
            },
            follow_redirects=False,
        )


def test_non_json_rate_limit_passes_status_and_back_off_headers():
    response = _get_through_hacker_news_route(
        httpx.Response(
            status_code=429,
            headers={
                "Retry-After": "30",
                "X-RateLimit-Remaining": "0",
                "RateLimit-Reason": "jira-burst-based",
                "Beta-RateLimit": '"global-app-quota";r=0;t=50',
                "Beta-Retry-After": "50",
                "Set-Cookie": "session=abc",
                "X-Upstream-Internal": "value",
            },
            content=b"",
        )
    )

    assert response.status_code == 429
    assert response.headers.get("retry-after") == "30"
    assert response.headers.get("x-ratelimit-remaining") == "0"
    assert response.headers.get("ratelimit-reason") == "jira-burst-based"
    assert response.headers.get("beta-ratelimit") == '"global-app-quota";r=0;t=50'
    assert response.headers.get("beta-retry-after") == "50"
    assert "set-cookie" not in response.headers
    assert "x-upstream-internal" not in response.headers
    assert response.headers.get(PROXY_ERROR_HEADER) == "upstream"
    assert response.json()["error"]["source"] == "upstream"


def test_non_json_upstream_error_body_is_not_forwarded():
    response = _get_through_hacker_news_route(
        httpx.Response(
            status_code=503,
            headers={"content-type": "text/html", "Retry-After": "120"},
            content=b"<html><body>Maintenance for jane@example.com</body></html>",
        )
    )

    assert response.status_code == 503
    assert response.headers.get("retry-after") == "120"
    assert "jane@example.com" not in response.text
    assert "html" not in response.text
    assert response.json()["error"]["source"] == "upstream"


def test_empty_upstream_success_passes_through():
    response = _get_through_hacker_news_route(httpx.Response(status_code=204))

    assert response.status_code == 204
    assert response.content == b""
    assert PROXY_ERROR_HEADER not in response.headers


@pytest.mark.parametrize("status_code", [201, 302])
def test_empty_upstream_success_keeps_headers(status_code):
    response = _get_through_hacker_news_route(
        httpx.Response(
            status_code=status_code,
            headers={"Location": "https://example.test/item/1", "Connection": "keep-alive"},
        )
    )

    assert response.status_code == status_code
    assert response.content == b""
    assert response.headers.get("location") == "https://example.test/item/1"
    assert PROXY_ERROR_HEADER not in response.headers


def test_json_upstream_error_is_still_redacted():
    response = _get_through_hacker_news_route(
        httpx.Response(status_code=429, headers={"Retry-After": "30"}, json={"title": "sensitive title"})
    )

    assert response.status_code == 429
    assert response.headers.get("retry-after") == "30"
    assert response.json()["title"] == guardette.config.REDACT_TOKEN
    assert PROXY_ERROR_HEADER not in response.headers


def test_non_json_upstream_success_is_still_blocked():
    response = _get_through_hacker_news_route(
        httpx.Response(
            status_code=200,
            headers={"content-type": "text/html"},
            content=b"<html><body>sensitive title</body></html>",
        )
    )

    assert response.status_code == 500
    assert "sensitive title" not in response.text
    assert response.json()["error"]["source"] == "proxy"
    assert response.headers.get(PROXY_ERROR_HEADER) == "proxy"
