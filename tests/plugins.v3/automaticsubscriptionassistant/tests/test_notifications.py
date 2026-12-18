"""新旧宿主的来源通知、模板预览与单次投递。"""

from functools import partial
from threading import Event, Lock
from unittest.mock import MagicMock

import pytest
from app.plugins.automaticsubscriptionassistant import (
    AutomaticSubscriptionAssistant as Plugin,
)
from app.plugins.automaticsubscriptionassistant.core.config import (
    PluginSettings,
    ProviderConfig,
    build_defaults,
)
from app.plugins.automaticsubscriptionassistant.core.dedup import SubscribedIndex
from app.plugins.automaticsubscriptionassistant.schemas import (
    ProviderSpec,
    RankMediaItem,
    SubscribeStatus,
)
from app.schemas.types import MessageType
from app.sdk.plugin import PluginChain, _PluginBase
from test_executor import _make_ctx, _make_store

HAS_TEMPLATES = hasattr(_PluginBase, "get_notification_types")


@pytest.fixture(params=["legacy", "templates"] if HAS_TEMPLATES else ["legacy"])
def templates(request, monkeypatch):
    """新宿主同时回归旧接口，旧宿主直接验证实际加载与发送。"""
    if request.param == "legacy":
        monkeypatch.delattr(_PluginBase, "get_notification_types", raising=False)
        return False
    return True


def assert_delivery(plugin, templates, notice_type, text):
    """验证单次投递和原始文案，返回经宿主 SDK 校验的模板变量。"""
    if not templates:
        plugin.chain.post_message.assert_not_called()
        plugin.systemmessage.put.assert_called_once_with(text, title=plugin.plugin_name)
        return
    plugin.systemmessage.put.assert_not_called()
    plugin.chain.post_message.assert_called_once()
    call = plugin.chain.post_message.call_args
    message = call.args[0]
    assert message.mtype == MessageType.Plugin
    assert message.ctype.value == "pluginMessage"
    assert message.plugin_notice.plugin_id == "AutomaticSubscriptionAssistant"
    assert message.plugin_notice.type == notice_type
    assert (message.title, message.text) == (plugin.plugin_name, text)
    return call.kwargs["_plugin_template_vars"]


def assert_no_delivery(plugin):
    """停用、取消时两个通知入口均不调用。"""
    plugin.systemmessage.put.assert_not_called()
    plugin.chain.post_message.assert_not_called()


class Source:
    def __init__(self, provider_id, behavior):
        self.provider_id = provider_id
        self.provider_name = provider_id
        self.behavior = behavior

    def get_spec(self):
        return ProviderSpec(self.provider_id, self.provider_name, "0 8 * * *")

    def fetch(self, options, context):
        if self.behavior == "cancelled":
            context.event.set()
            return
        if self.behavior in {"completed", "partial"}:
            yield RankMediaItem(title="未识别作品")
        if self.behavior in {"failed", "partial"}:
            raise RuntimeError("source unavailable")


def plugin_for(monkeypatch, sources, config):
    import app.plugins.automaticsubscriptionassistant as entry

    plugin = Plugin.__new__(Plugin)
    ctx = _make_ctx()
    ctx.chain.recognize_media.return_value = None
    plugin.chain = ctx.chain
    plugin._downloadchain, plugin._subscribechain = (
        ctx.downloadchain,
        ctx.subscribechain,
    )
    plugin._event = Event()
    plugin._database_ready = True
    plugin._settings = PluginSettings(config)
    plugin._run_lock, plugin._run_state = Lock(), {}
    plugin._providers = list(sources.values())
    plugin.systemmessage = MagicMock()
    plugin.get_data = MagicMock()
    plugin.save_data = MagicMock()
    history, _ = _make_store()
    plugin._history_store = lambda: history
    plugin.blacklist_store = lambda: ctx.blacklist
    monkeypatch.setattr(entry.registry, "get", sources.get)
    return plugin


@pytest.mark.parametrize(
    "provider_id", ["douban", "popular", "mikan", "netflix", "maoyan"]
)
@pytest.mark.parametrize("notify", [True, False])
@pytest.mark.parametrize(
    "behavior,notice_type,suffix",
    [
        ("completed", "run_completed", "运行完成（未识别：1）"),
        ("empty", "run_empty", "运行完成，本次未获取到待处理条目"),
        ("failed", "run_failed", "运行失败：source unavailable"),
        ("partial", "run_partial_failure", "运行失败：source unavailable；已处理结果（未识别：1）"),
    ],
)
def test_source_switch_controls_results_and_failures(
    monkeypatch, templates, provider_id, notify, behavior, notice_type, suffix
):
    source = Source(provider_id, behavior)
    plugin = plugin_for(
        monkeypatch,
        {provider_id: source},
        {
            # 旧全局值不作为通知回退或总开关。
            "global": {"notify": not notify},
            "providers": {provider_id: {"notify": notify}},
        },
    )
    plugin.run_provider(provider_id, SubscribedIndex())
    assert plugin._run_state == {}
    if not notify:
        assert_no_delivery(plugin)
        return
    variables = assert_delivery(plugin, templates, notice_type, provider_id + suffix)
    if templates:
        count = int(behavior in {"completed", "partial"})
        assert variables["provider_id"] == variables["provider_name"] == provider_id
        assert variables["total"] == variables["stats"]["unrecognized"] == count
        assert variables["stats"]["subscribed"] == 0
        assert variables["summary"] == ("未识别：1" if count else "")
        assert variables["error"] == ("source unavailable" if behavior in {"failed", "partial"} else "")
        assert variables["cron"] == ""


def test_two_sources_share_no_notification_switch(monkeypatch, templates):
    sources = {pid: Source(pid, "empty") for pid in ("douban", "netflix")}
    plugin = plugin_for(
        monkeypatch,
        sources,
        {"providers": {"douban": {"notify": True}, "netflix": {"notify": False}}},
    )
    plugin.run_provider("netflix", SubscribedIndex())
    plugin.run_provider("douban", SubscribedIndex())
    assert_delivery(plugin, templates, "run_empty", "douban运行完成，本次未获取到待处理条目")


def test_cancelled_old_run_sends_no_completion(monkeypatch):
    plugin = plugin_for(
        monkeypatch,
        {"douban": Source("douban", "cancelled")},
        {"providers": {"douban": {"notify": True}}},
    )
    plugin.run_provider("douban", SubscribedIndex())
    assert_no_delivery(plugin)


def test_notification_failure_is_not_retried_as_a_job_failure(monkeypatch, templates):
    plugin = plugin_for(
        monkeypatch,
        {"douban": Source("douban", "empty")},
        {"providers": {"douban": {"notify": True}}},
    )
    sender = plugin.chain.post_message if templates else plugin.systemmessage.put
    sender.side_effect = TypeError("notification unavailable")
    plugin.run_provider("douban", SubscribedIndex())
    assert_delivery(plugin, templates, "run_empty", "douban运行完成，本次未获取到待处理条目")
    assert plugin._run_state == {}


def test_unexpected_runner_failure_uses_source_switch(monkeypatch, templates):
    import app.plugins.automaticsubscriptionassistant as entry

    plugin = plugin_for(
        monkeypatch,
        {"douban": Source("douban", "empty")},
        {"providers": {"douban": {"notify": True}}},
    )
    runner = MagicMock()
    runner.run.side_effect = RuntimeError("unexpected runner failure")
    monkeypatch.setattr(entry, "ProviderRunner", MagicMock(return_value=runner))
    plugin.run_provider("douban", SubscribedIndex())
    assert_delivery(plugin, templates, "run_failed", "douban运行失败：unexpected runner failure")


def test_notify_defaults_are_explicit_for_every_source():
    specs = [
        Source(pid, "empty").get_spec()
        for pid in ("douban", "popular", "mikan", "netflix", "maoyan")
    ]
    defaults = build_defaults(specs)
    assert "notify" not in defaults["global"]
    for spec in specs:
        assert defaults["providers"][spec.provider_id]["notify"] is False
        assert ProviderConfig({}, spec).notify is False
        assert ProviderConfig({"notify": "yes"}, spec).notify is True


@pytest.mark.parametrize("notify", [True, False])
def test_invalid_schedule_notice_obeys_source_switch(monkeypatch, templates, notify):
    plugin = plugin_for(
        monkeypatch,
        {"douban": Source("douban", "empty")},
        {
            "global": {"enabled": True},
            "providers": {
                "douban": {"enabled": True, "notify": notify, "cron": "invalid"}
            },
        },
    )
    assert plugin.get_service() == []
    if not notify:
        assert_no_delivery(plugin)
        return
    variables = assert_delivery(plugin, templates, "invalid_cron", "douban 的定时表达式非法：invalid")
    if templates:
        assert variables["cron"] == "invalid"
        assert variables["total"] == 0


def test_schedule_delivery_failure_does_not_skip_other_sources(monkeypatch, templates):
    sources = {pid: Source(pid, "empty") for pid in ("douban", "spotify")}
    plugin = plugin_for(
        monkeypatch,
        sources,
        {
            "global": {"enabled": True},
            "providers": {
                "douban": {"enabled": True, "notify": True, "cron": "invalid"},
                "spotify": {"enabled": True, "cron": "0 8 * * *"},
            },
        },
    )
    sender = plugin.chain.post_message if templates else plugin.systemmessage.put
    sender.side_effect = RuntimeError("notification unavailable")
    assert [job["func_kwargs"] for job in plugin.get_service()] == [{"provider_id": "spotify"}]
    assert_delivery(plugin, templates, "invalid_cron", "douban 的定时表达式非法：invalid")


def test_notification_catalog_without_plugin_initialization(templates):
    """未启用插件也能预览所有场景，旧版宿主没有声明。"""
    declarations = Plugin.__new__(Plugin).get_notification_types()
    if not templates:
        assert declarations == []
        return

    from app.sdk.notification import PluginNotificationSample, PluginNotificationType

    assert [item.type for item in declarations] == [
        "run_completed", "run_empty", "run_partial_failure", "run_failed", "invalid_cron"
    ]
    for item in declarations:
        assert isinstance(item, PluginNotificationType)
        assert item.name and item.description
        sample = item.sample
        assert isinstance(sample, PluginNotificationSample)
        assert sample.title == Plugin.plugin_name
        values = sample.variables
        assert values["provider_name"] in sample.text
        assert values["summary"] in sample.text and values["error"] in sample.text
        assert values["cron"] in sample.text
        assert set(values["stats"]) == {status.value for status in SubscribeStatus}
        assert sum(values["stats"].values()) == values["total"]


@pytest.mark.skipif(not HAS_TEMPLATES, reason="旧版宿主无插件模板渲染器")
@pytest.mark.parametrize("custom", [False, True])
def test_host_renders_provider_notice(monkeypatch, custom):
    """通过真实 SDK 与主程序处理链渲染，隔离配置、历史和外部投递。"""
    from app.application.messaging import message as messaging

    source = Source("spotify", "partial")
    source.provider_name = "Spotify 音乐榜单"
    plugin = plugin_for(
        monkeypatch, {"spotify": source}, {"providers": {"spotify": {"notify": True}}}
    )
    config = MagicMock()
    config.get.return_value = {
        "pluginMessage": {"title": "{{ notice.plugin_name }} · {{ provider_name }}"},
        "pluginMessage:AutomaticSubscriptionAssistant": {
            "text": "{% if notice.type == 'run_partial_failure' %}{{ error }}，"
                    "未识别 {{ stats.unrecognized }}/{{ total }}{% endif %}"
        },
    } if custom else {}
    monkeypatch.setattr(messaging, "get_configured_system_config", lambda: config)
    plugin.chain.post_message.side_effect = partial(PluginChain.post_message, plugin.chain)
    plugin.run_provider("spotify", SubscribedIndex())
    plugin.chain.messageoper.add.assert_called_once()
    rendered = plugin.chain.messageoper.add.call_args.kwargs
    if custom:
        assert rendered["title"] == "自动订阅助手 · Spotify 音乐榜单"
        assert rendered["text"] == "source unavailable，未识别 1/1"
    else:
        assert rendered["title"] == Plugin.plugin_name
        assert rendered["text"] == "Spotify 音乐榜单运行失败：source unavailable；已处理结果（未识别：1）"
