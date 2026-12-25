"""The hub's Bambu Cloud sign-in is renewed before it runs out, and never made worse by trying."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select

from backend.app.api.routes.cloud import clear_token, store_token
from backend.app.models.settings import Settings
from backend.app.services import bambu_cloud as bc, bambu_login_renewal as renewal
from backend.app.services.bambu_cloud import BambuCloudService
from backend.app.services.bambu_cloud_credentials import (
    CLOUD_REFRESH_KEY,
    CLOUD_RENEW_AT_KEY,
    CLOUD_TOKEN_INVALID_KEY,
    CLOUD_TOKEN_KEY,
)
from backend.app.services.secret_fields import is_secret_setting_key

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def answer(status: int, body: object = None):
    said = MagicMock(spec=httpx.Response)
    said.status_code, said.text, said.headers = status, "", {}
    said.json = MagicMock(return_value=body) if body is not None else MagicMock(side_effect=ValueError("not json"))
    return said


@pytest.fixture
def bambu(monkeypatch, test_engine):
    """Bambu's side: what it answers to a renewal, and whether it takes the new token."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setattr(renewal, "async_session", async_sessionmaker(test_engine, expire_on_commit=False))
    client = MagicMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=answer(200, {"accessToken": "new", "refreshToken": "new-refresh"}))
    client.get = AsyncMock(return_value=answer(200, {}))
    monkeypatch.setattr(bc, "_shared_http_client", client)
    bc.invalidate_validation_cache()
    yield client
    bc.invalidate_validation_cache()


async def rows(db) -> dict[str, str]:
    db.expire_all()
    return {row.key: row.value for row in (await db.execute(select(Settings))).scalars().all()}


async def test_a_sign_in_from_before_renews_with_its_own_token(db_session, bambu):
    db_session.add(Settings(key=CLOUD_TOKEN_KEY, value="old"))
    await db_session.commit()
    assert await renewal.renew_if_due(NOW) is True
    assert bambu.post.await_args.kwargs["json"] == {"refreshToken": "old"}
    kept = await rows(db_session)
    assert (kept[CLOUD_TOKEN_KEY], kept[CLOUD_REFRESH_KEY]) == ("new", "new-refresh")
    assert datetime.fromisoformat(kept[CLOUD_RENEW_AT_KEY]) == NOW + renewal.EVERY
    # Nothing more until the week is over; then with what Bambu gave last time.
    assert await renewal.renew_if_due(NOW + timedelta(days=6)) is None
    assert await renewal.renew_if_due(NOW + timedelta(days=8)) is True
    assert bambu.post.await_args.kwargs["json"] == {"refreshToken": "new-refresh"}


async def test_a_refusal_leaves_the_sign_in_and_waits_a_week(db_session, bambu):
    await store_token(db_session, "old", "a@example.com", "global", None, refresh_token="r")
    bambu.post.return_value = answer(401, {"error": "Please login."})
    assert await renewal.renew_if_due(NOW) is False
    kept = await rows(db_session)
    assert (kept[CLOUD_TOKEN_KEY], kept[CLOUD_REFRESH_KEY]) == ("old", "r")
    assert CLOUD_TOKEN_INVALID_KEY not in kept
    assert await renewal.renew_if_due(NOW + timedelta(days=1)) is None


@pytest.mark.parametrize("said", [httpx.ConnectError("away"), answer(503), answer(429), answer(200)])
async def test_nobody_answering_is_asked_again_soon(db_session, bambu, said):
    await store_token(db_session, "old", "a@example.com", "global", None)
    bambu.post.side_effect = said if isinstance(said, Exception) else None
    bambu.post.return_value = said
    assert await renewal.renew_if_due(NOW) is None
    kept = await rows(db_session)
    assert kept[CLOUD_TOKEN_KEY] == "old" and CLOUD_RENEW_AT_KEY not in kept


async def test_a_new_token_that_bambu_refuses_replaces_nothing(db_session, bambu):
    await store_token(db_session, "old", "a@example.com", "global", None)
    bambu.get.return_value = answer(401, {"code": 4, "error": "Please login.", "message": ""})
    assert await renewal.renew_if_due(NOW) is False
    assert (await rows(db_session))[CLOUD_TOKEN_KEY] == "old"


async def test_a_new_sign_in_meanwhile_wins(db_session, bambu, monkeypatch):
    await store_token(db_session, "old", "a@example.com", "global", None)

    async def renew(self, refresh):
        await store_token(db_session, "theirs", "a@example.com", "global", None)
        self.access_token = "new"
        return True

    monkeypatch.setattr(BambuCloudService, "renew", renew)
    assert await renewal.renew_if_due(NOW) is None
    kept = await rows(db_session)
    assert kept[CLOUD_TOKEN_KEY] == "theirs" and CLOUD_RENEW_AT_KEY not in kept


async def test_nothing_to_renew(db_session, bambu):
    assert await renewal.renew_if_due(NOW) is None
    db_session.add_all([Settings(key=CLOUD_TOKEN_KEY, value="dead"), Settings(key=CLOUD_TOKEN_INVALID_KEY, value="x")])
    await db_session.commit()
    assert await renewal.renew_if_due(NOW) is None
    bambu.post.assert_not_awaited()


async def test_signing_out_takes_all_of_it(db_session, bambu):
    await store_token(db_session, "old", "a@example.com", "global", None, refresh_token="r")
    assert await renewal.renew_if_due(NOW) is True
    await clear_token(db_session, None)
    assert not [key for key in await rows(db_session) if key.startswith("bambu_cloud")]


def test_both_are_secrets_in_backups_and_support_files():
    assert is_secret_setting_key(CLOUD_REFRESH_KEY) and is_secret_setting_key(CLOUD_RENEW_AT_KEY)
