"""Opt-in PostgreSQL integration. Only a disposable, socket-only test cluster."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core import auth
from app.core.db import async_session_factory
from app.main import app
from app.routers.invitations import NewInvitation


@pytest.mark.parametrize("invalid", ["test", "a@@example.com", "a@exa mple.com", "x@a..b"])
def test_invalid_email(invalid):
    with pytest.raises(ValueError):
        NewInvitation(email=invalid)


@pytest.fixture
async def isolated(monkeypatch):
    if os.getenv("INSYTA_INVITATION_SOCKET_TEST") != "1":
        pytest.skip("Requires a private Unix-socket cluster and a separate non-bypass app role")
    admin_url, app_url = [
        make_url(os.environ[key]) for key in ("TEST_DATABASE_URL", "DATABASE_URL")
    ]
    assert not app_url.host and not admin_url.host
    assert admin_url.query["host"] == app_url.query["host"]
    assert admin_url.query["host"].startswith("/tmp/ins249.")
    assert admin_url.database == app_url.database == "ins249_test"
    async with async_session_factory.begin() as session:
        assert await session.scalar(
            text(
                "SELECT inet_server_addr() IS NULL AND current_database()='ins249_test' AND current_user='insyta_app'"
            )
        )
        assert not await session.scalar(
            text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
        )
    identities = {}

    def account(verified=True):
        sub = str(uuid.uuid4())
        identities[sub] = {
            "sub": sub,
            "email": f"{sub}@example.invalid",
            "email_verified": verified,
        }
        return {"Authorization": "Bearer " + sub}, identities[sub]

    monkeypatch.setattr(auth, "_decode_token", identities.__getitem__)
    engine = create_async_engine(admin_url)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/api/v1/"
        ) as client:
            yield client, account, engine
    finally:
        await engine.dispose()


async def provision(client, headers):
    result = await client.post("auth/bootstrap", headers=headers)
    assert result.status_code == 200
    return result.json()["org_id"]


async def project(client, headers, name):
    result = await client.post("projects", headers=headers, json={"name": name})
    assert result.status_code == 201
    return result.json()["publicId"]


async def test_one_winner_preserves_primary_and_restricts_viewer(isolated):
    client, account, engine = isolated
    owner, _ = account()
    recipient, target = account()
    other, _ = account()
    primary = await provision(client, recipient)
    org = await provision(client, owner)
    project_id = await project(client, owner, "Visible")
    hidden = await project(client, owner, "Hidden")
    path = f"projects/{project_id}/invitations"
    address = {"email": target["email"].upper()}
    duplicate = await asyncio.gather(
        *(client.post(path, headers=owner, json=address) for _ in range(2))
    )
    assert sorted(r.status_code for r in duplicate) == [201, 409]
    result = next(r for r in duplicate if r.status_code == 201)
    body = result.json()
    assert result.headers["cache-control"] == "no-store"
    assert body["status"] == "pending"
    assert datetime.fromisoformat(body["expiresAt"]) - datetime.fromisoformat(
        body["createdAt"]
    ) == timedelta(hours=48)
    assert "token" not in (await client.get(path, headers=owner)).text
    async with async_session_factory.begin() as session:
        assert not await session.scalar(text("SELECT count(*) FROM project_invitations"))
    async with engine.begin() as db:
        stored = await db.scalar(
            text("SELECT token_hash FROM project_invitations WHERE id=:id"),
            {"id": uuid.UUID(body["id"])},
        )
        assert len(stored) == 64 and stored != body["token"]
    accept = "invitations/accept"
    payload = {"token": body["token"]}
    assert (await client.post(accept, json=payload)).status_code == 401
    assert (await client.post(accept, headers=other, json=payload)).status_code == 403
    selected = {**recipient, "X-Insyta-Org": org}
    assert (await client.get("projects", headers=selected)).status_code == 403
    attempts = await asyncio.gather(
        *(client.post(accept, headers=recipient, json=payload) for _ in range(2))
    )
    assert sorted(r.status_code for r in attempts) == [200, 410]
    assert next(r.json() for r in attempts if r.status_code == 200) == {
        "orgId": org,
        "projectId": project_id,
        "role": "viewer",
    }
    assert await provision(client, recipient) == primary
    assert (await client.get("me", headers=recipient)).json()["role"] == "owner"
    assert (await client.get("me", headers=selected)).json()["role"] == "viewer"
    memberships = (await client.get("auth/organizations", headers=selected)).json()
    assert memberships["currentOrgId"] == org
    assert [m["orgId"] for m in memberships["organizations"]] == [primary, org]
    assert [p["publicId"] for p in (await client.get("projects", headers=selected)).json()] == [
        project_id
    ]
    assert (await client.get(f"projects/{hidden}/reviewers", headers=selected)).status_code == 404
    assert (
        await client.patch(
            f"projects/{project_id}", headers=selected, json={"name": "Unauthorized"}
        )
    ).status_code == 403
    assert (
        await client.post("projects", headers=selected, json={"name": "Unauthorized"})
    ).status_code == 403
    assert (await client.get(path, headers=selected)).status_code == 403
    assert (await client.post(path, headers=selected, json=address)).status_code == 403
    assert (await client.get(path, headers=owner)).json()["invitations"][0]["status"] == "accepted"
    assert (await client.post(path, headers=owner, json=address)).status_code == 409
    second = (
        await client.post(f"projects/{hidden}/invitations", headers=owner, json=address)
    ).json()
    assert (
        await client.post(accept, headers=recipient, json={"token": second["token"]})
    ).status_code == 200
    assert {p["publicId"] for p in (await client.get("projects", headers=selected)).json()} == {
        project_id,
        hidden,
    }


async def test_current_contact_follows_membership_and_preserves_invitation(isolated):
    client, account, engine = isolated
    owner, admin = account()
    guest, identity = account()
    await provision(client, guest)  # Different organization, same verified subject.
    org = await provision(client, owner)
    project_id = await project(client, owner, "Equipo")
    path = f"projects/{project_id}/invitations"
    original = identity["email"]
    invitation = (await client.post(path, headers=owner, json={"email": original})).json()
    joined = await client.post(
        "invitations/accept", headers=guest, json={"token": invitation["token"]}
    )
    assert joined.status_code == 200
    current = f"{identity['sub']}@current.invalid"
    async with engine.begin() as db:
        member = (
            await db.execute(
                text(
                    "UPDATE users SET email=:current WHERE supabase_user_id=:sub AND org_id=:org "
                    "RETURNING id, public_id"
                ),
                {"current": current, "sub": identity["sub"], "org": uuid.UUID(org)},
            )
        ).one()
    result = (await client.get(path, headers=owner)).json()
    assert result["invitations"][0]["email"] == current
    assert len(result["contacts"]) == 2
    assert {"id": member.public_id, "email": current, "role": "viewer"} in result["contacts"]
    assert {c["email"] for c in result["contacts"]} == {admin["email"], current}
    pending = await client.post(path, headers=owner, json={"email": original})
    assert pending.status_code == 201
    result = (await client.get(path, headers=owner)).json()
    assert {i["status"]: i["email"] for i in result["invitations"]} == {
        "pending": original,
        "accepted": current,
    }
    async with engine.begin() as db:
        stored = await db.execute(
            text("SELECT email, accepted_by_user_id FROM project_invitations WHERE id=:id"),
            {"id": uuid.UUID(invitation["id"])},
        )
        assert stored.one() == (original, member.id)
        await db.execute(
            text("UPDATE users SET allowed_project_ids='[]' WHERE id=:id"), {"id": member.id}
        )
    result = (await client.get(path, headers=owner)).json()
    assert {c["email"] for c in result["contacts"]} == {admin["email"]}
    assert {i["email"] for i in result["invitations"]} == {original}
    async with engine.begin() as db:
        await db.execute(text("DELETE FROM users WHERE id=:id"), {"id": member.id})
        stored = await db.execute(
            text("SELECT email, accepted_by_user_id FROM project_invitations WHERE id=:id"),
            {"id": uuid.UUID(invitation["id"])},
        )
        assert stored.one() == (original, None)
    result = (await client.get(path, headers=owner)).json()
    assert {i["status"]: i["email"] for i in result["invitations"]} == {
        "pending": original,
        "accepted": original,
    }


async def test_expiration_and_verified_gotrue_identity(isolated):
    client, account, engine = isolated
    owner, _ = account()
    guest, identity = account(False)
    identity["user_metadata"] = {"email_verified": True}
    await provision(client, owner)
    project_id = await project(client, owner, "Proyecto")
    path = f"projects/{project_id}/invitations"
    address = {"email": identity["email"]}
    first = (await client.post(path, headers=owner, json=address)).json()
    accept = "invitations/accept"
    assert (
        await client.post(accept, headers=guest, json={"token": first["token"]})
    ).status_code == 403
    async with engine.begin() as db:
        await db.execute(
            text("UPDATE project_invitations SET expires_at=:at WHERE id=:id"),
            {"at": datetime.now(UTC) - timedelta(seconds=1), "id": uuid.UUID(first["id"])},
        )
        await db.execute(text("CREATE SCHEMA IF NOT EXISTS auth"))
        await db.execute(
            text(
                "CREATE TABLE IF NOT EXISTS auth.users (id uuid PRIMARY KEY, email text, email_confirmed_at timestamptz)"
            )
        )
        await db.execute(
            text("INSERT INTO auth.users VALUES (:id,:email,now())"),
            {"id": uuid.UUID(identity["sub"]), "email": identity["email"]},
        )
    assert (
        await client.post(accept, headers=guest, json={"token": first["token"]})
    ).status_code == 410
    second = (await client.post(path, headers=owner, json=address)).json()
    assert (
        await client.post(accept, headers=guest, json={"token": second["token"]})
    ).status_code == 200
    assert (await client.get("me", headers=guest)).json()["role"] == "viewer"
    async with engine.begin() as db:
        await db.execute(
            text("UPDATE users SET role='reader', email=:email WHERE supabase_user_id=:sub"),
            {"email": "reader@current.invalid", "sub": identity["sub"]},
        )
    assert (await client.get(path, headers=guest)).status_code == 403
    result = (await client.get(path, headers=owner)).json()
    assert {i["status"]: i["email"] for i in result["invitations"]} == {
        "expired": address["email"],
        "accepted": "reader@current.invalid",
    }
    assert {c["role"] for c in result["contacts"]} == {"reader", "owner"}


@pytest.mark.parametrize("metadata", [None, 4, [], {"full_name": {}}, {"full_name": "  \0\t"}])
def test_display_name_ignores_non_text_and_empty_metadata(metadata):
    assert auth._display_name(metadata) is None


def test_display_name_removes_controls_and_caps_at_column_limit():
    assert auth._display_name({"full_name": " Ana\n \u202e Sol "}) == "Ana Sol"
    assert auth._display_name({"full_name": "Á" * 250}) == "Á" * 200


async def test_names_follow_verified_subject_without_replacing_saved_names(isolated):
    client, account, _ = isolated
    owner, owner_claims = account()
    owner_claims["user_metadata"] = {"full_name": "  Ana    Sol "}
    org = await provision(client, owner)
    assert (await client.get("me", headers=owner)).json()["fullName"] == "Ana Sol"
    project_id = await project(client, owner, "Equipo")
    guest, guest_claims = account()
    await provision(client, guest)
    assert (await client.get("me", headers=guest)).json()["fullName"] is None
    guest_claims["user_metadata"] = {"full_name": "Julián Paz", "role": "admin"}
    invitation = await client.post(
        f"projects/{project_id}/invitations", headers=owner, json={"email": guest_claims["email"]}
    )
    joined = await client.post(
        "invitations/accept", headers=guest, json={"token": invitation.json()["token"]}
    )
    assert joined.json()["role"] == "viewer"
    roster = (await client.get(f"projects/{project_id}/reviewers", headers=owner)).json()
    assert {m["name"] for m in roster["members"]} == {"Ana Sol", "Julián Paz"}
    await provision(client, guest)
    assert (await client.get("me", headers=guest)).json()["fullName"] == "Julián Paz"
    guest_claims["user_metadata"]["full_name"] = "Otra persona"
    await provision(client, guest)
    for headers in (guest, {**guest, "X-Insyta-Org": org}):
        assert (await client.get("me", headers=headers)).json()["fullName"] == "Julián Paz"
