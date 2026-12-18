"""来源通知的默认正文、模板变量、预览样本与旧版宿主兼容。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.schemas.types import MessageType
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from ..schemas import ProviderSpec

try:
    from app.sdk.notification import PluginNotificationSample, PluginNotificationType
except ModuleNotFoundError as exc:  # 旧版宿主没有通知模板 SDK，仍使用原有站内提示。
    if exc.name != "app.sdk.notification":
        raise
    PluginNotificationSample = PluginNotificationType = None

STATUS_LABELS = {
    "subscribed": "已订阅",
    "media_exists": "媒体库已存在",
    "subscription_exists": "订阅已存在",
    "already_handled": "已处理",
    "filtered": "已过滤",
    "blacklisted": "已忽略",
    "unrecognized": "未识别",
    "error": "异常",
}


def _supports_templates() -> bool:
    """旧版 post_message 也接受 **kwargs，不能以调用是否报错判断模板支持。"""
    return PluginNotificationType is not None and callable(
        getattr(_PluginBase, "get_notification_types", None)
    )


@dataclass(frozen=True)
class _Notice:
    """实际发送与预览共用的通知类型、默认正文和模板变量。"""

    type: str
    text: str
    variables: dict[str, Any]


def _build_notice(
    spec: ProviderSpec,
    *,
    stats: dict[str, int] | None = None,
    error: str | None = None,
    invalid_cron: str | None = None,
) -> _Notice:
    """保留原正文的状态顺序，模板计数补零，便于不同结果复用同一模板。"""
    name = spec.provider_name
    stats = stats or {}
    summary = "，".join(
        f"{STATUS_LABELS.get(key, key)}：{value}" for key, value in stats.items()
    )
    if invalid_cron is not None:
        notice_type = "invalid_cron"
        text = f"{name} 的定时表达式非法：{invalid_cron}"
    elif error is not None:
        notice_type = "run_partial_failure" if stats else "run_failed"
        text = f"{name}运行失败：{error}"
        if summary:
            text += f"；已处理结果（{summary}）"
    elif stats:
        notice_type = "run_completed"
        text = f"{name}运行完成（{summary}）"
    else:
        notice_type = "run_empty"
        text = f"{name}运行完成，本次未获取到待处理条目"
    return _Notice(
        type=notice_type,
        text=text,
        variables={
            "provider_id": spec.provider_id,
            "provider_name": name,
            "total": sum(stats.values()),
            "stats": dict.fromkeys(STATUS_LABELS, 0) | stats,
            "summary": summary,
            "error": error or "",
            "cron": invalid_cron or "",
        },
    )


def notification_types(title: str) -> list[PluginNotificationType]:
    """提供固定预览样本，插件未启用时也无需访问配置、数据库或来源。"""
    if not _supports_templates():
        return []
    source = ProviderSpec("douban", "豆瓣榜单", "0 8 * * *")
    examples = [
        ("运行完成", "来源运行结束，汇总各状态数量。",
         _build_notice(source, stats={"subscribed": 2, "filtered": 3})),
        ("空结果", "来源运行结束，没有待处理条目。", _build_notice(source)),
        ("部分处理后失败", "来源中途失败，合并已处理的统计和错误原因。",
         _build_notice(source, stats={"subscribed": 1}, error="下一页请求超时")),
        ("运行失败", "来源运行失败，没有可汇总的处理结果。",
         _build_notice(source, error="榜单请求超时")),
        ("定时表达式非法", "来源定时表达式无效，已跳过该定时任务。",
         _build_notice(source, invalid_cron="0 25 * * *")),
    ]
    return [
        PluginNotificationType(
            type=notice.type,
            name=name,
            description=description,
            sample=PluginNotificationSample(
                title=title, text=notice.text, variables=notice.variables
            ),
        )
        for name, description, notice in examples
    ]


def send_notice(
    plugin: _PluginBase,
    spec: ProviderSpec,
    *,
    stats: dict[str, int] | None = None,
    error: str | None = None,
    invalid_cron: str | None = None,
) -> None:
    """发送一次通知，投递异常不重发，也不影响任务结果或其他来源的注册。"""
    try:
        notice = _build_notice(spec, stats=stats, error=error, invalid_cron=invalid_cron)
        if not _supports_templates():
            plugin.systemmessage.put(notice.text, title=plugin.plugin_name)
            return
        plugin.post_message(
            mtype=MessageType.Plugin,
            title=plugin.plugin_name,
            text=notice.text,
            notice_type=notice.type,
            template_vars=notice.variables,
        )
    except Exception as exc:  # noqa: BLE001 - 宿主可能已完成部分投递
        logger.warning(f"{spec.provider_name} 通知发送失败: {exc}")
