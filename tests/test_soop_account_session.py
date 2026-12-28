import asyncio
from functools import partial
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from requests import Request
from streamlink import Streamlink

from app.config import Settings
from app.services import recorder, soop_subscription
from app.streamlink_plugins.sooprec import SoopRecorder


@pytest.mark.asyncio
async def test_account_session_prefers_file_and_refreshes_only_when_invalid(tmp_path, monkeypatch):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("account=browser\n", encoding="utf-8")
    valid_cookies = {"account=browser"}
    login_requests = []
    valid_status = 200

    def handle(request):
        if request.url == soop_subscription.ACCOUNT_INFO_URL:
            valid = request.headers.get("Cookie") in valid_cookies
            return httpx.Response(
                valid_status, json={"CHANNEL": {"LOGIN_ID": "viewer" if valid else ""}}
            )
        assert request.url == soop_subscription.LOGIN_URL
        login_requests.append(request)
        cookie = f"account=login-{len(login_requests)}"
        valid_cookies.add(cookie)
        return httpx.Response(200, json={"RESULT": 1}, headers={"Set-Cookie": cookie})

    monkeypatch.setattr(
        soop_subscription.httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(soop_subscription, "ACCOUNT_LOGIN_RETRY_SEC", 0)
    session = soop_subscription.SoopAccountSession()
    get_cookies = partial(
        session.get_cookies,
        cookies_txt_path=str(cookie_file),
        username="viewer",
        password="account-password",
        headers={},
    )

    assert await get_cookies() == ({"account": "browser"}, "cookies_txt")
    assert len(login_requests) == 0
    valid_cookies.clear()
    assert await asyncio.gather(get_cookies(), get_cookies()) == [
        ({"account": "login-1"}, "username_password"),
        ({"account": "login-1"}, "username_password"),
    ]
    assert len(login_requests) == 1

    cookie_file.unlink()
    valid_status = 503
    assert await get_cookies() == ({"account": "login-1"}, "username_password")
    assert len(login_requests) == 1
    valid_status = 200
    valid_cookies.clear()
    assert await get_cookies() == ({"account": "login-2"}, "username_password")
    assert len(login_requests) == 2


@pytest.mark.asyncio
async def test_account_session_throttles_failed_logins_and_allows_credentials_update(monkeypatch):
    login = AsyncMock(side_effect=[{}, {"account": "updated"}])
    monkeypatch.setattr(soop_subscription, "_create_direct_login_cookies", login)
    session = soop_subscription.SoopAccountSession()
    get_cookies = partial(
        session.get_cookies, cookies_txt_path=None, username="viewer", headers={}
    )
    assert await get_cookies(password="wrong") == ({}, "none")
    assert await get_cookies(password="wrong") == ({}, "none")
    assert login.await_count == 1
    assert await get_cookies(password="updated") == ({"account": "updated"}, "username_password")
    assert await get_cookies(password=None) == ({}, "none")
    assert login.await_count == 2


@pytest.mark.asyncio
async def test_recording_retries_share_the_account_login_across_resolvers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager = recorder.RecorderManager(Settings(_env_file=None))
    monkeypatch.setattr(manager, "_validate_binaries", lambda: None)
    monkeypatch.setattr(recorder.recording_model, "update_recording_fields", Mock())
    monkeypatch.setattr(recorder.event_log_model, "add_event_log", Mock())
    monkeypatch.setattr(
        recorder.settings_model,
        "get_auth_credentials",
        lambda settings: {"username": "viewer", "password": "account-password"},
    )
    get_proxy = Mock(side_effect=[{"proxy_url": "http://proxy.test:8080"}, {}, {}])
    monkeypatch.setattr(recorder.settings_model, "get_proxy_settings", get_proxy)

    login = AsyncMock(return_value={"account": "current"})
    monkeypatch.setattr(soop_subscription, "_create_direct_login_cookies", login)
    monkeypatch.setattr(soop_subscription, "_account_session_valid", AsyncMock(return_value=True))
    resolve = AsyncMock(side_effect=recorder.StreamUrlNotReadyError("no streams"))
    monkeypatch.setattr(manager, "_resolve_stream_url", resolve)
    channel_info = AsyncMock(return_value={"RESULT": -1})
    monkeypatch.setattr(soop_subscription, "_fetch_channel_info", channel_info)

    channel = {"id": 1, "user_id": "channel", "stream_password": "wrong-room-password"}
    recording = {"id": 1, "channel_id": 1, "broad_no": 1}
    for _ in range(2):
        result = await manager.ensure_recording(channel=channel, recording=recording, payload={})
        assert result.standby_status == "standby_no_stream"
    subscription = await manager.ensure_recording(
        channel=channel, recording=recording, payload={"subscriptionOnly": 1}
    )
    assert subscription.error and "SOOP RESULT=-1" in subscription.error
    login.assert_awaited_once()
    for call in resolve.await_args_list:
        command, = call.args
        assert "--no-plugin-cache" in command
        assert "account=current" in command
        assert "wrong-room-password" in command
        assert "account-password" not in command
    assert channel_info.await_args.args[0].cookies.get("account") == "current"


def test_streamlink_account_cookie_stays_on_soop_playback_hosts():
    session = Streamlink(options={"no-plugin-cache": True, "http-cookies": {"account": "current"}})
    try:
        SoopRecorder(session, "https://play.sooplive.co.kr/channel")
        http = session.http
        for url in ("https://play.sooplive.co.kr/channel", SoopRecorder.CHANNEL_API_URL):
            assert http.prepare_request(Request("GET", url)).headers["Cookie"] == "account=current"
        cdn = http.prepare_request(Request("GET", "https://cdn.example.test"))
        assert "Cookie" not in cdn.headers
    finally:
        session.http.close()
