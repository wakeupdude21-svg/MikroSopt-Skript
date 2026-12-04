"""Tests for FastAPI endpoints, authentication, management commands, and Discord Interactions."""

from __future__ import annotations

import json

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.discord_notifier import DiscordNotifier
from tests.conftest import make_mock_client


def _auth_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.api_auth_token.get_secret_value()}"}


def test_health_and_auth_enforcement(make_settings):
    settings = make_settings()
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    app = create_app(settings=settings, notifier=notifier)

    with TestClient(app) as tc:
        health = tc.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["database"] == "ok"
        assert health.json()["timezone"] == "Asia/Kathmandu"

        # Missing auth
        assert tc.get("/api/v1/today").status_code == 401
        assert tc.get("/commands/status").status_code == 401
        # Wrong token
        assert (
            tc.get("/api/v1/today", headers={"Authorization": "Bearer wrong-token"}).status_code
            == 401
        )


def test_commands_and_manual_activity_api(make_settings):
    settings = make_settings()
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    app = create_app(settings=settings, notifier=notifier)
    headers = _auth_headers(settings)

    with TestClient(app) as tc:
        created = tc.post(
            "/api/v1/activities",
            headers=headers,
            json={
                "title": "Bing Daily Quiz",
                "category": "quiz",
                "points_estimate": 30,
                "notes": "Complete manually tonight",
            },
        )
        assert created.status_code == 201
        act_id = created.json()["id"]

        patched = tc.patch(
            f"/api/v1/activities/{act_id}",
            headers=headers,
            json={"status": "completed"},
        )
        assert patched.status_code == 200
        assert patched.json()["status"] == "completed"

        note_resp = tc.put(
            "/api/v1/notes",
            headers=headers,
            json={"note": "Streak safe for today"},
        )
        assert note_resp.status_code == 200
        assert note_resp.json()["note"] == "Streak safe for today"

        for cmd_path, expected_cmd in [
            ("/commands/status", "/status"),
            ("/commands/today", "/today"),
            ("/commands/history", "/history"),
            ("/commands/help", "/help"),
        ]:
            resp = tc.get(cmd_path, headers=headers)
            assert resp.status_code == 200
            assert resp.json()["command"] == expected_cmd

        # Inspector disabled by default
        inspect_resp = tc.post(
            "/api/v1/inspect",
            headers=headers,
            json={"url": "https://rewards.bing.com/"},
        )
        assert inspect_resp.status_code == 403

        # Invalid date query rejected cleanly
        bad_date = tc.get("/api/v1/today?target_date=not-a-date", headers=headers)
        assert bad_date.status_code == 422


def test_production_mode_hides_debug_docs_endpoints(make_settings):
    settings = make_settings(environment="production")
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    app = create_app(settings=settings, notifier=notifier)

    with TestClient(app) as tc:
        assert tc.get("/docs").status_code == 404
        assert tc.get("/redoc").status_code == 404
        assert tc.get("/openapi.json").status_code == 404
        assert tc.get("/health").status_code == 200


def test_discord_interactions_ed25519_verification_and_commands(make_settings):
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_key_hex = public_bytes.hex()

    settings = make_settings(discord_public_key=public_key_hex)
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    app = create_app(settings=settings, notifier=notifier)

    def sign_payload(payload: dict, timestamp: str = "1700000000") -> tuple[bytes, dict[str, str]]:
        body = json.dumps(payload).encode("utf-8")
        sig = private_key.sign(timestamp.encode("utf-8") + body).hex()
        return body, {
            "X-Signature-Ed25519": sig,
            "X-Signature-Timestamp": timestamp,
            "Content-Type": "application/json",
        }

    with TestClient(app) as tc:
        # Invalid signature rejected
        bad = tc.post(
            "/discord/interactions",
            content=b'{"type":1}',
            headers={
                "X-Signature-Ed25519": "00" * 64,
                "X-Signature-Timestamp": "1700000000",
            },
        )
        assert bad.status_code == 401

        # PING (type 1)
        body, hdrs = sign_payload({"type": 1})
        ping_resp = tc.post("/discord/interactions", content=body, headers=hdrs)
        assert ping_resp.status_code == 200
        assert ping_resp.json() == {"type": 1}

        # Slash commands (type 2)
        for cmd in ("status", "today", "history", "help"):
            body, hdrs = sign_payload({"type": 2, "data": {"name": cmd}})
            resp = tc.post("/discord/interactions", content=body, headers=hdrs)
            assert resp.status_code == 200
            data = resp.json()
            assert data["type"] == 4
            assert len(data["data"]["embeds"]) == 1
