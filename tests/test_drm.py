import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from streamlink import PluginError, Streamlink

from app.config import Settings
from app.db import initialize_database
from app.main import app
from app.models import channel, dashboard, event_log, recording
from app.routers.ui import templates
from app.services import soop_subscription
from app.services.poller import Supervisor
from app.services.soop_probe import ProbeResult, ProbeStatus
from app.streamlink_plugins.sooprec import SoopRecorder


@pytest.mark.parametrize(
    "response,code",
    [
        ({"RESULT": 1, "DRM": "1"}, "SOOPREC_DRM"),
        ({"RESULT": "-15"}, "SOOPREC_DRM_NOT_KR"),
    ],
)
def test_plugin_detects_drm_in_live_and_aid(monkeypatch, response, code):
    session = Streamlink(options={"no-plugin-cache": True, "http-proxy": "http://proxy.test"})
    plugin = SoopRecorder(session, "https://play.sooplive.co.kr/test/42")

    def post(url, *, data, schema):
        assert url == plugin.CHANNEL_API_URL
        assert bool(session.http.proxies) == (data["type"] == "aid")
        return schema.validate(json.dumps({"CHANNEL": response}))

    monkeypatch.setattr(session.http, "post", post)
    try:
        with pytest.raises(PluginError, match=f"^{code}$"):
            plugin._get_channel_info("test", "42")
        with pytest.raises(PluginError, match=f"^{code}$"):
            plugin._get_hls_key("test", "42", "original", "")
        assert not session.http.proxies
        response.update(RESULT=1, DRM=0, AID="test-aid")
        assert plugin._get_hls_key("test", "42", "original", "") == (1, "test-aid")
        response.update(RESULT=-6, DRM=1)
        assert plugin._get_channel_info("test", "42")[0] == -6
    finally:
        session.http.close()


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(_env_file=None)
    initialize_database(settings)
    channel.create_channel(
        settings,
        user_id="test",
        display_name=None,
        enabled=True,
        skip_subscription_plus=False,
        output_template=None,
        stream_password=None,
        preferred_quality="best",
    )
    supervisor = Supervisor(settings)
    monkeypatch.setattr(supervisor.recorder, "_validate_binaries", lambda: None)
    monkeypatch.setattr(app.state, "settings", settings, raising=False)
    monkeypatch.setattr(app.state, "supervisor", supervisor, raising=False)
    return supervisor


async def poll(supervisor, payload):
    item = channel.get_channel(supervisor.settings, 1)
    await supervisor._handle_live(
        item,
        ProbeResult(ProbeStatus.LIVE, payload),
        allow_auto_start=True,
        manual_record_requested=False,
    )
    await asyncio.gather(*(t.task for t in supervisor._recording_start_tasks.values()))
    return channel.get_channel(supervisor.settings, 1)["last_status"]


@pytest.mark.asyncio
async def test_drm_wait_and_same_broadcast_recovery(supervisor, monkeypatch):
    settings = supervisor.settings
    payload = {"broadNo": 42}
    blocked = SimpleNamespace(
        returncode=1, communicate=AsyncMock(return_value=(b"error: SOOPREC_DRM_NOT_KR\n", b""))
    )
    ready = SimpleNamespace(
        returncode=0, communicate=AsyncMock(return_value=(b"https://example.test/live\n", b""))
    )
    capture = SimpleNamespace(returncode=None)
    spawn = AsyncMock(side_effect=[blocked, blocked, ready, capture])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(supervisor.recorder, "_watch_process", AsyncMock())
    assert await poll(supervisor, payload) == "standby_drm"
    assert await poll(supervisor, payload) == "standby_drm"
    assert spawn.await_count == 2
    assert supervisor.recorder.active_count == 0
    assert not list(Path(settings.temp_root_dir).iterdir())
    assert dashboard.fetch_dashboard_summary(settings) == {
        "total_channels": 1,
        "enabled_channels": 1,
        "online_channels": 1,
        "recording_channels": 0,
        "error_channels": 0,
    }
    assert [e["event_type"] for e in event_log.list_recent_event_logs(settings)] == ["drm_detected"]
    (session,) = recording.list_recent_recordings(settings)
    assert session["status"] == "standby_drm"
    assert "지역" in session["error_message"]
    assert await poll(supervisor, payload) == "recording"
    assert supervisor.recorder.active_count == 1
    (resumed,) = recording.list_recent_recordings(settings)
    assert resumed["id"] == session["id"]
    assert resumed["error_message"] is None
    events = [e["event_type"] for e in event_log.list_recent_event_logs(settings)]
    assert events == ["drm_recovered", "record_start", "drm_detected"]


@pytest.mark.asyncio
async def test_drm_dashboard_and_manual_retry(supervisor, monkeypatch):
    monkeypatch.setattr(
        templates.env.loader,
        "searchpath",
        [str(Path(__file__).resolve().parents[1] / "app/templates")],
    )
    blocked = SimpleNamespace(
        returncode=1, communicate=AsyncMock(return_value=(b"error: SOOPREC_DRM\n", b""))
    )
    spawn = AsyncMock(return_value=blocked)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    payload = {"broadNo": 42}
    assert await poll(supervisor, payload) == "standby_drm"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        page = (await client.get("/")).text
        badge = '<span class="status standby_drm">DRM 해제 대기</span>'
        assert page.count(badge) == 2
        assert badge in (await client.get("/channels")).text
        assert "DRM 감지" in page and "/dashboard/channels/1/retry" in page
        assert (await client.get("/api/channels/1")).json()["last_status"] == "standby_drm"
        response = await client.post("/dashboard/channels/1/retry")
        assert response.status_code == 303
    monkeypatch.setattr(supervisor, "_is_probe_due", lambda *args: False)
    monkeypatch.setattr(
        supervisor, "_run_probe", AsyncMock(return_value=ProbeResult(ProbeStatus.LIVE, payload))
    )
    await supervisor._poll_channels()
    await asyncio.gather(*(t.task for t in supervisor._recording_start_tasks.values()))
    await supervisor._maintenance_task
    assert spawn.await_count == 2
    assert len(event_log.list_recent_event_logs(supervisor.settings)) == 1


@pytest.mark.asyncio
async def test_late_drm_check_cannot_restore_offline_or_affect_new_broadcast(
    supervisor, monkeypatch
):
    settings = supervisor.settings
    blocked = SimpleNamespace(
        returncode=1, communicate=AsyncMock(return_value=(b"error: SOOPREC_DRM\n", b""))
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=blocked))
    assert await poll(supervisor, {"broadNo": 42}) == "standby_drm"
    pending = asyncio.Event()
    finish = asyncio.Event()

    async def delayed():
        pending.set()
        await finish.wait()
        return b"error: SOOPREC_DRM\n", b""

    blocked.communicate.side_effect = delayed
    task = asyncio.create_task(poll(supervisor, {"broadNo": 42}))
    try:
        await asyncio.wait_for(pending.wait(), 3)
        item = channel.get_channel(settings, 1)
        assert item["last_status"] == "standby_drm"
        await supervisor._handle_offline(item)
    finally:
        finish.set()
        await task
    assert channel.get_channel(settings, 1)["last_status"] == "offline"
    blocked.communicate.side_effect = None
    blocked.communicate.return_value = (b"error: No playable streams\n", b"")
    assert await poll(supervisor, {"broadNo": 43}) == "standby_no_stream"
    sessions = recording.list_recent_recordings(settings)
    assert [row["broad_no"] for row in sessions] == [43, 42]
    assert [e["event_type"] for e in event_log.list_recent_event_logs(settings)] == [
        "stream_url_unavailable",
        "drm_detected",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_at", ["live", "aid"])
async def test_subscription_drm_stops_before_media(supervisor, monkeypatch, blocked_at):
    def handle(request):
        if blocked_at == "live":
            data = {"RESULT": 1, "DRM": 1}
        elif b"type=aid" in request.content:
            data = {"RESULT": -15}
        else:
            data = {"RESULT": 1, "DRM": 0}
        return httpx.Response(200, json={"CHANNEL": data})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(soop_subscription.httpx, "AsyncClient", lambda **kwargs: client)
    assert await poll(supervisor, {"broadNo": 42, "subscriptionOnly": 1}) == "standby_drm"
    assert not supervisor.recorder.active_count
