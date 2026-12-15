"""Project contacts. The opt-in fixture requires a disposable RLS database."""

import csv
import io
import uuid

import pytest
from sqlalchemy import text

from app.services.client_contacts import contacts_csv
from app.services.client_profile import _display_name
from app.workers.parsers import get_parser
from app.workers.processor import process_conversations
from tests.test_invitations import isolated as isolated
from tests.test_invitations import project, provision

HEADER = "conversation_id,role,content,timestamp,contact_name,contact_phone\r\n"
STAMP = "2026-01-01T00:00:00Z"


def test_phone_in_display_name_is_not_a_public_label():
    assert _display_name("(351) 555-0123", "chat").startswith("cliente #")


def test_contacts_merge_latest_per_identity_not_shared_names():
    raw = contacts_csv(
        [
            ("a", 'Ángel "Sol", López', None),
            ("a", "Nombre anterior", "12345678"),
            ("b", 'Ángel "Sol", López', "87654321"),
        ],
        "both",
    )
    assert list(csv.reader(io.StringIO(raw.decode("utf-8-sig")))) == [
        ["Nombre", "Teléfono"],
        ['Ángel "Sol", López', "12345678"],
        ['Ángel "Sol", López', "87654321"],
    ]


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20"])
def test_contact_names_are_text_even_with_leading_whitespace(prefix):
    raw = contacts_csv([("a", f"\t\r\n{prefix}SUM(1,2)", None)], "names")
    assert list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))[1] == [f"'{prefix}SUM(1,2)"]


def test_no_export_for_ids_placeholders_or_missing_selected_field():
    rows = [
        ("+54 (351) 555-0123", "cliente #1fa4e5", "+543515550123"),
        ("12345678", "12345678", "12345678"),
        ("ig-123", "Grupo · 1a2b3c", None),
        ("other", "Usuario de Instagram", "2026-01-01"),
        ("foo", "a" * 64, "llamar al 12345678"),
    ]
    assert contacts_csv(rows, "both") == b""
    assert contacts_csv([("a", None, "+543515550111")], "names") == b""
    assert contacts_csv([("a", "Ana", None)], "phones") == b""


@pytest.mark.parametrize("platform", ["wati", "custom_sdk"])
def test_canonical_phone_is_optional_and_explicit(platform):
    raw = (
        HEADER
        + f'a,user,Hola,{STAMP},"Peña, María",\r\n'
        + f"a,bot,Hola,{STAMP},,+54 9 351-555-0123\r\n"
        + f"87654321,user,+54 9 351 555 1111,{STAMP},,\r\n"
        + f"c,user,Hola,{STAMP},,=1+12345678\r\n"
    )
    named, numeric, invalid = get_parser(platform)(raw.encode())
    assert (named.contact_name, named.contact_phone) == ("Peña, María", "+5493515550123")
    assert numeric.contact_phone is invalid.contact_phone is None


@pytest.mark.parametrize(
    ("senders", "expected"),
    [
        (["Tienda", "+54 9 351 555 0222"], "+5493515550222"),
        (["Tienda", "12345678"], None),
        (["+54 9 351 555 0222"], None),
        (["Tienda", "+54 9 351 555 0222", "Otra persona"], None),
        (["Tienda", "María"], None),
    ],
)
def test_whatsapp_phone_requires_a_single_identifiable_customer(senders, expected):
    raw = "".join(f"22/3/2025 14:05 - {s}: +54 9 351 555 1111\n" for s in senders)
    conversation = next(get_parser("whatsapp")(raw.encode()))
    assert conversation.contact_phone == expected


def read_csv(response):
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.content.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))


async def test_project_contacts_only_for_admins_with_real_data(isolated, monkeypatch):
    client, account, engine = isolated
    monkeypatch.setattr("app.services.anonymizer._get_presidio", lambda: None)
    owner, identity = account()
    outsider, _ = account()
    org = uuid.UUID(await provision(client, owner))
    await provision(client, outsider)
    pid = await project(client, owner, "Contactos")
    empty_pid = await project(client, owner, "Vacío")
    path = f"projects/{pid}/clients/contacts.csv"
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers=outsider)).status_code == 404
    assert (await client.get(path + "?fields=all", headers=owner)).status_code == 422
    empty = await client.get(path, headers=owner)
    assert empty.status_code == 204 and not empty.content
    assert empty.headers["cache-control"] == "no-store"
    async with engine.begin() as db:
        project_id = await db.scalar(text("SELECT id FROM projects WHERE public_id=:p"), {"p": pid})
        agent_id = await db.scalar(
            text(
                "INSERT INTO agents (public_id, org_id, project_id, slug, name, platform) "
                "VALUES (:id, :o, :p, 'agent', 'A', 'custom_sdk') RETURNING id"
            ),
            {"o": org, "p": project_id, "id": f"agt_{uuid.uuid4().hex}"},
        )
    sample = (
        HEADER
        + f'a,user,Hola,{STAMP},"Peña, María",+54 9 351 555 0123\r\n'
        + f'b,user,Hola,{STAMP},"  =FOO(1,2)",\r\n'
        + f"c,user,Hola,{STAMP},,03515550123\r\n"
        + f"12345678,user,3515550123,{STAMP},,\r\n"
        + f"351-555-0124,user,Hola,{STAMP},cliente #abcdef,\r\n"
        + f"raw,user,Hola,{STAMP},+54 9 351 555 0125,\r\n"
        + f"removed,user,Hola,{STAMP},Eliminada,\r\n"
    )
    await process_conversations(
        parsed=get_parser("custom_sdk")(sample.encode()),
        project_id=project_id,
        org_id=org,
        agent_id=agent_id,
    )
    async with engine.begin() as db:
        assert (
            await db.scalar(
                text(
                    "SELECT contact_phone FROM conversations WHERE agent_id=:a AND external_id='12345678'"
                ),
                {"a": agent_id},
            )
            is None
        )
        await db.execute(
            text(
                "UPDATE conversations SET contact_phone='3515550124' WHERE agent_id=:a AND external_id='351-555-0124'"
            ),
            {"a": agent_id},
        )
        await db.execute(
            text(
                "UPDATE conversations SET is_deleted=true WHERE agent_id=:a AND external_id='removed'"
            ),
            {"a": agent_id},
        )
    both = read_csv(await client.get(path + "?fields=both", headers=owner))
    assert both[0] == ["Nombre", "Teléfono"]
    assert sorted(both[1:]) == sorted(
        [["Peña, María", "'+5493515550123"], ["'=FOO(1,2)", ""], ["", "03515550123"]]
    )
    names = read_csv(await client.get(path + "?fields=names", headers=owner))
    assert names[0] == ["Nombre"]
    assert sorted(names[1:]) == [["'=FOO(1,2)"], ["Peña, María"]]
    phones = read_csv(await client.get(path + "?fields=phones", headers=owner))
    assert phones[0] == ["Teléfono"]
    assert sorted(phones[1:]) == [["'+5493515550123"], ["03515550123"]]
    assert (await client.get(path.replace(pid, empty_pid), headers=owner)).status_code == 204
    for role in ("admin", "viewer", "reader", "editor", "member"):
        async with engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE users SET role=:role, allowed_project_ids=jsonb_build_array(CAST(:p AS text)) WHERE supabase_user_id=:sub"
                ),
                {"role": role, "p": str(project_id), "sub": identity["sub"]},
            )
        result = await client.get(path, headers=owner)
        metrics = await client.get(path.replace("contacts.csv", "export.csv"), headers=owner)
        assert metrics.status_code == 200
        assert ("Peña" in metrics.text) == (role == "admin")
        if role == "admin":
            assert read_csv(result) == both
        else:
            assert result.status_code == 403
            assert "Peña" not in result.text
