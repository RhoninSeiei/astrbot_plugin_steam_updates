"""Exercise real core contracts with synthetic configuration and API clients.

Run separately from the SDK stubs, with the selected AstrBot checkout on PYTHONPATH.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import jwt
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from PIL import Image as PILImage

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.platform.platform import Platform
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    QQOfficialPlatformAdapter,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_adapter import (
    QQOfficialWebhookPlatformAdapter,
)
from astrbot.core.star.context import Context
from astrbot.core.star.star import StarMetadata
from astrbot.core.star.star_manager import PluginManager
from astrbot.dashboard.api import plugins as dashboard_plugins
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.plugin_page_service import PluginPageService

from smoke_core import module, root, schema


async def exercise(directory: Path) -> None:
    config = AstrBotConfig(str(directory / "plugin.json"), schema=schema)
    config["game_updates"]["steam_web_api_key"] = "synthetic-key"
    context = object.__new__(Context)
    context.registered_web_apis = []
    context.astrbot_config_mgr = SimpleNamespace(get_conf=lambda _umo: {})
    context.get_using_provider_async = AsyncMock(
        return_value=SimpleNamespace(meta=lambda: SimpleNamespace(id="synthetic-provider"))
    )

    qq = object.__new__(QQOfficialPlatformAdapter)
    qq.config = {"id": "test-qq"}
    qq.use_markdown_default = True  # Only 4.29.4 reads this attribute.
    qq._allow_group_proactive_send = True
    qq._session_last_message_id = {}
    qq._session_scene = {}
    api = SimpleNamespace(post_group_message=AsyncMock(return_value={"id": "test-receipt"}))
    qq.client = SimpleNamespace(api=api)
    other = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="test-other", name="test"),
        send_by_session=AsyncMock(),
    )
    context.platform_manager = SimpleNamespace(platform_insts=[qq, other])
    context.message_history_manager = SimpleNamespace(insert_message_chain=AsyncMock())

    with patch.object(module.StarTools, "get_data_dir", return_value=directory / "state"):
        first = module.Main(context, config)
        synthetic_qq = "test-qq:GroupMessage:client_TEST-GROUP"
        synthetic_other = "test-other:GroupMessage:room:with:separator"
        qq_target = first._parse_notify_target(synthetic_qq, target_index=0)
        other_target = first._parse_notify_target(synthetic_other, target_index=1)
        assert qq_target and other_target
        assert await first._resolve_llm_provider_id(synthetic_other) == "synthetic-provider"
        context.get_using_provider_async.assert_awaited_once_with(synthetic_other)

        with patch.object(Platform, "send_by_session", new=AsyncMock()):
            cold = await first._push_text([qq_target, other_target], "test *literal*")
            api.post_group_message.assert_not_awaited()
            assert cold.failed == [qq_target] and cold.succeeded == [other_target], (
                "QQ Official cold route was counted as sent"
            )
            qq.remember_session_scene("TEST-GROUP", "group")
            config["basic_settings"]["qq_official_plain_text"] = True
            warm = await first._push_text([qq_target, other_target], "test *literal*")
            assert not warm.failed and warm.succeeded == [qq_target, other_target]
            kwargs = api.post_group_message.await_args.kwargs
            assert kwargs["group_openid"] == "TEST-GROUP" and "msg_id" not in kwargs
            assert kwargs["content"] == "test *literal*" and "markdown" not in kwargs
            session, other_chain = other.send_by_session.await_args.args
            assert session.session_id == "room:with:separator" and other_chain.use_markdown_ is None
            config["basic_settings"]["qq_official_plain_text"] = False
            await first._push_text([qq_target], "platform default")
            assert "markdown" in api.post_group_message.await_args.kwargs
            image = BytesIO()
            PILImage.new("RGB", (2, 2)).save(image, "PNG")
            media = {"file_info": "synthetic-file"}
            with patch.object(
                QQOfficialMessageEvent, "upload_group_and_c2c_image",
                new=AsyncMock(return_value=media),
            ):
                pushed = await first._push_image([qq_target], image.getvalue())
            assert pushed.succeeded == [qq_target]
            payload = api.post_group_message.await_args.kwargs
            assert payload["msg_type"] == 7 and payload["media"] == media

        metadata = StarMetadata(
            name=module.PLUGIN_ID, root_dir_name=root.name, activated=True,
            star_cls=first, star_cls_type=type(first),
        )
        context.get_all_stars = lambda: [metadata]
        manager = SimpleNamespace(context=context, plugin_store_path=str(root.parent))
        secret = "synthetic-dashboard-token-secret-for-tests"
        service = PluginPageService(manager, config={"dashboard": {"jwt_secret": secret}})
        app = FastAPI()
        app.state.jwt_secret = secret
        app.state.core_lifecycle = SimpleNamespace(star_context=context)
        app.include_router(dashboard_plugins.legacy_router)
        app.include_router(dashboard_plugins.router, prefix="/api/v1")
        app.dependency_overrides[dashboard_plugins.get_page_service] = lambda: service

        @app.exception_handler(ApiError)
        async def handle_api_error(_request, error):
            return JSONResponse({"status": "error"}, status_code=error.status_code)

        token = jwt.encode({"username": "synthetic-admin"}, secret, algorithm="HS256")
        auth = {"Authorization": "Bearer " + token}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tests") as http:
            prefix = f"/api/plug/{module.PLUGIN_ID}"
            assert (await http.get(prefix + "/settings")).status_code == 401
            assert (await http.post(prefix + "/settings", json={})).status_code == 401
            result = await http.get(prefix + "/settings", headers=auth)
            settings = result.json()["data"]
            assert settings["groups"]["game_updates"]["values"]["steam_web_api_key"] == ""
            assert settings["secrets"]["steam_web_api_key"]
            listed = await http.get(prefix + "/dashboard", headers=auth)
            assert len(listed.json()["data"]["calendar"]) == 7
            entry = await http.get("/api/plugin/page/entry", headers=auth, params={
                "name": module.PLUGIN_ID, "view": "steam-updates", "page": "steam-updates",
            })
            assert entry.json()["status"] == "ok", entry.json()
            view_path = entry.json()["data"]["content_path"]
            page = await http.get(view_path, headers=auth)
            assert page.status_code == 200, page.status_code
            assert 'id="settings-groups"' in page.text
            assert "/api/plugin/page/bridge-sdk.js?" in page.text
            asset = await http.get(page.url.join("app.js"))
            assert asset.status_code == 200 and "AstrBotPluginView" in asset.text
            settings_body = {
                "revision": settings["revision"],
                "groups": {"content_processing": {"llm_timeout_sec": 20}},
            }
            assert (await http.post(prefix + "/settings", json=settings_body, headers=auth)).status_code == 409
            # Core terminates by looking for terminate() on the registered Main class.
            # Exercise a running poll so cancellation and file-lock cleanup are observable.
            started = asyncio.Event()

            async def blocked_poll():
                started.set()
                await asyncio.Event().wait()

            first._poll_once = blocked_poll
            first._next_poll_time = lambda now: now
            await first.initialize()
            await asyncio.wait_for(started.wait(), timeout=2)
            before = first._poll_task
            assert first._poll_lock_owner
            saved = await http.post(prefix + "/settings", json=settings_body, headers=auth)
            assert saved.status_code == 200, saved.text
            persisted = json.loads(Path(config.config_path).read_text(encoding="utf-8-sig"))
            assert persisted["content_processing"]["llm_timeout_sec"] == 20
            assert (await http.post(prefix + "/settings", json=settings_body, headers=auth)).status_code == 409
            await PluginManager._terminate_plugin(metadata)
            assert before and before.done() and not first._poll_lock_owner
            assert first._stop_event.is_set() and first._client is None
            assert not first._poll_instance_path.exists()
            next_instance = module.Main(context, config)
            next_instance._next_poll_time = lambda now: now + timedelta(hours=1)
            metadata.star_cls = next_instance
            await next_instance.initialize()
            try:
                assert next_instance._is_current_poll_instance() and next_instance._try_acquire_poll_lock()
                assert len(context.registered_web_apis) == 8
                status = await http.get(prefix + "/settings", headers=auth)
                assert status.json()["data"]["revision"] != settings["revision"]
            finally:
                await PluginManager._terminate_plugin(metadata)


async def exercise_persisted_poll(directory: Path, adapter_type) -> None:
    directory.mkdir()
    qq_umo = "test-qq:GroupMessage:client_TEST-GROUP"
    other_umo = "test-other:GroupMessage:room:with:separator"
    config_path = directory / "poll-config.json"
    config = AstrBotConfig(str(config_path), schema=schema)
    config["basic_settings"].update(notify_umos=[qq_umo, other_umo], message_mode="text")
    config["game_updates"]["steam_appids"] = ["730", "570"]
    config["free_games"]["free_games_enable"] = False
    config["subscription_settings"]["sessions"] = [
        {"__template_key": "session", "umo": qq_umo, "steam_appids": ["730"]},
        {"__template_key": "session", "umo": other_umo, "steam_appids": ["730", "570"]},
    ]
    config.save_config()

    context = object.__new__(Context)
    context.registered_web_apis = []
    context.astrbot_config_mgr = SimpleNamespace(get_conf=lambda _umo: {
        "provider_ltm_settings": {"group_message_history_enable": True},
    })
    history = AsyncMock()
    context.message_history_manager = SimpleNamespace(insert_message_chain=history)
    context.send_message = AsyncMock(wraps=context.send_message)
    qq = object.__new__(adapter_type)
    qq.config = {"id": "test-qq"}
    qq.use_markdown_default = True
    qq._allow_group_proactive_send = True
    qq._session_scene = {}
    qq._session_last_message_id = {}
    post = AsyncMock(return_value={"id": "test-receipt"})
    qq.client = SimpleNamespace(api=SimpleNamespace(post_group_message=post))
    other = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="test-other", name="test"),
        send_by_session=AsyncMock(),
    )
    context.platform_manager = SimpleNamespace(platform_insts=[qq, other])
    supports_receipt = getattr(context, "supports_proactive_send_receipt", None)
    explicit_receipts = callable(supports_receipt) and supports_receipt(qq_umo)
    now = int(datetime(2026, 12, 1, 16, 5, tzinfo=timezone.utc).timestamp())

    def item(gid, date, appid="730"):
        return module.NewsItem(gid, gid, "https://example.invalid/news", gid, date, appid)

    news = {
        "730": [item("cross-midnight", now - 600), item("24h-boundary", now - 86400),
                item("older-than-24h", now - 86401)],
        "570": [item("other-only", now - 60, "570")],
    }

    async def fetch(appids, _count, *, only_today):
        assert appids == ["730", "570"] and not only_today
        return news, set()

    async def run_scheduled_poll():
        instance = module.Main(context, AstrBotConfig(str(config_path), schema=schema))
        instance._fetch_news_for_appids = fetch
        instance._resolve_app_names = AsyncMock(return_value={"730": "Game A", "570": "Game B"})
        done = asyncio.get_running_loop().create_future()
        poll_once = instance._poll_once

        async def observed_poll():
            try:
                await poll_once()
            except Exception as exc:
                done.set_exception(exc)
            else:
                done.set_result(instance._load_state())

        instance._poll_once = observed_poll
        instance._next_poll_time = lambda clock: clock + timedelta(
            seconds=3600 if done.done() else 0.01,
        )
        await instance.initialize()
        try:
            return await asyncio.wait_for(done, timeout=3)
        finally:
            await instance.terminate()
            assert not instance._poll_lock_owner and not instance._poll_instance_path.exists()

    def recorded(state, umo, kind="news"):
        ref = module.Main._target_ref(umo)
        return set(json.loads(state.get(f"delivery:{ref}:{kind}:730", "[]")))

    def sent_to(umo):
        return sum(call.kwargs["session"] == umo for call in context.send_message.await_args_list)

    with (
        patch.object(module.StarTools, "get_data_dir", return_value=directory / "poll-state"),
        patch.object(module.time, "time", return_value=now),
        patch.object(Platform, "send_by_session", new=AsyncMock()),
    ):
        cold_state = await run_scheduled_poll()
        post.assert_not_awaited()
        assert sent_to(qq_umo) == int(explicit_receipts)
        assert [receipt.kwargs["user_id"] for receipt in history.await_args_list] == [other_umo]
        other.send_by_session.assert_awaited_once()
        other_text = other.send_by_session.await_args.args[1].get_plain_text()
        assert all(gid in other_text for gid in ("cross-midnight", "24h-boundary", "other-only"))
        assert "older-than-24h" not in other_text
        assert recorded(cold_state, qq_umo) == {"older-than-24h"}
        assert recorded(cold_state, other_umo) == {"cross-midnight", "24h-boundary", "older-than-24h"}

        qq.remember_session_scene("TEST-GROUP", "group")
        warm_state = await run_scheduled_poll()
        post.assert_awaited_once()
        other.send_by_session.assert_awaited_once()
        qq_text = post.await_args.kwargs["markdown"]["content"]
        assert all(gid in qq_text for gid in ("cross-midnight", "24h-boundary"))
        assert "older-than-24h" not in qq_text and "other-only" not in qq_text
        assert recorded(warm_state, qq_umo) == recorded(warm_state, other_umo)

        restarted_state = await run_scheduled_poll()
        post.assert_awaited_once()
        other.send_by_session.assert_awaited_once()
        assert restarted_state == warm_state

        news["730"].insert(0, item("definite-retry", now - 10))
        qq._session_scene.clear()
        qq._session_last_message_id.clear()
        rejected_state = await run_scheduled_poll()
        assert post.await_count == 1 and other.send_by_session.await_count == 2
        assert "definite-retry" not in recorded(rejected_state, qq_umo)
        assert "definite-retry" in recorded(rejected_state, other_umo)

        qq.remember_session_scene("TEST-GROUP", "group")
        retried_state = await run_scheduled_poll()
        assert post.await_count == 2 and other.send_by_session.await_count == 2
        assert "definite-retry" in post.await_args.kwargs["markdown"]["content"]
        assert recorded(retried_state, qq_umo) == recorded(retried_state, other_umo)

        news["730"].insert(0, item("uncertain-receipt", now))
        post.side_effect = RuntimeError("receipt not available") if explicit_receipts else TimeoutError()
        uncertain_state = await run_scheduled_poll()
        assert "uncertain-receipt" in recorded(uncertain_state, qq_umo, "news_uncertain")
        assert "uncertain-receipt" not in recorded(uncertain_state, other_umo, "news_uncertain")
        assert post.await_count == other.send_by_session.await_count == 3

        post.side_effect = None
        assert await run_scheduled_poll() == uncertain_state
        assert post.await_count == other.send_by_session.await_count == 3
        assert [receipt.kwargs["user_id"] for receipt in history.await_args_list].count(qq_umo) == 2


with TemporaryDirectory(prefix="steam-core-compat-") as temp:
    directory = Path(temp)
    asyncio.run(exercise(directory))
    print("PASS: real core routes, view bridge, active instance, async provider, QQ routing and poll lock")
    for adapter_type in (QQOfficialPlatformAdapter, QQOfficialWebhookPlatformAdapter):
        asyncio.run(exercise_persisted_poll(directory / adapter_type.__name__, adapter_type))
        print(f"PASS: {adapter_type.__name__}, seven scheduled polls, explicit/stock cold & uncertain receipts, persisted dedup")
