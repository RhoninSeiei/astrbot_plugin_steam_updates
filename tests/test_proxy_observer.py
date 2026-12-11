import asyncio
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import httpx

from support import _load_module


OBSERVER_MODULE = "astrbot.core.utils.http_client_observers"


class ProxyObserverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _load_module()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(self.module.StarTools, "get_data_dir", return_value=Path(tmp.name)):
            self.plugin = self.module.Main(None, {
                "proxy_mode": "system", "proxy_url": "http://proxy.invalid:7890",
            })
        self.addAsyncCleanup(self.plugin.terminate)

    def _observer_module(self, observer):
        module = types.ModuleType(OBSERVER_MODULE)
        module.observe_httpx_client = observer
        return patch.dict(sys.modules, {OBSERVER_MODULE: module})

    async def test_primary_pool_and_ephemeral_proxy_fallback_are_observed_once(self):
        observer = Mock(side_effect=lambda client, **_labels: client)
        response = httpx.Response(200, json={"ok": True})
        primary = Mock(request=AsyncMock(side_effect=httpx.ConnectError("synthetic error")), aclose=AsyncMock())
        fallback = Mock(request=AsyncMock(return_value=response))
        fallback.__aenter__ = AsyncMock(return_value=fallback)
        fallback.__aexit__ = AsyncMock(return_value=False)
        url = "https://example.invalid/announcements"

        with self._observer_module(observer), patch.object(
            self.module.httpx, "AsyncClient", side_effect=[primary, fallback],
        ) as factory:
            await self.plugin._ensure_http_client()
            self.assertIs(await self.plugin._request_with_network_fallback("GET", url), response)

        self.assertEqual([call.args[0] for call in observer.call_args_list], [primary, fallback])
        for call in observer.call_args_list:
            self.assertEqual(call.kwargs, {"component": "plugin", "target": "generic"})
        self.assertTrue(factory.call_args_list[0].kwargs["trust_env"])
        self.assertEqual(factory.call_args_list[1].kwargs["proxy"], "http://proxy.invalid:7890")
        primary.request.assert_awaited_once_with("GET", url)
        fallback.request.assert_awaited_once_with("GET", url)
        fallback.__aexit__.assert_awaited_once()

    async def test_absent_or_failing_observer_leaves_httpx_usable(self):
        for observer in (None, Mock(side_effect=RuntimeError("optional observer failed"))):
            with self.subTest(absent=observer is None):
                components = (
                    patch.dict(sys.modules, {OBSERVER_MODULE: None}) if observer is None
                    else self._observer_module(observer)
                )
                with components:
                    async with self.plugin._build_http_client() as client:
                        self.assertIsInstance(client, httpx.AsyncClient)
                        self.assertFalse(client.is_closed)
                self.assertTrue(client.is_closed)

    async def test_cancellation_never_enters_a_fallback(self):
        primary = Mock(request=AsyncMock(side_effect=asyncio.CancelledError), aclose=AsyncMock())
        with self._observer_module(Mock()), patch.object(
            self.module.httpx, "AsyncClient", return_value=primary,
        ) as factory:
            with self.assertRaises(asyncio.CancelledError):
                await self.plugin._request_with_network_fallback("GET", "https://example.invalid/news")
            factory.assert_called_once()

    async def test_user_error_text_carries_only_the_business_failure(self):
        self.plugin._resolve_app_names = AsyncMock(return_value={"730": "Fixture Game"})
        sections = await self.plugin._build_query_error_sections({"730"})
        self.assertEqual(
            self.plugin._build_text_message(sections, "2026/12/12 09:00").strip(),
            "更新日志\n发布时间：2026/12/12 09:00\n\n【Fixture Game】\nSteam 查询失败，暂时无法获取公告",
        )
