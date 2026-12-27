# -*- coding: utf-8 -*-
"""
异步 GitHub Releases 更新检查模块
仅在用户手动触发时于后台线程发起请求，平时零后台联网开销；
纯 Python 标准库实现，零新增第三方依赖。
"""

import json
import re
import urllib.error
import urllib.request
import webbrowser

from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import QMessageBox

from logger import get_logger
from version import APP_NAME, APP_VERSION, GITHUB_LATEST_API_URL, GITHUB_RELEASES_URL

log = get_logger("updater")

# 持有活动检查线程引用，防止局部作用域结束导致 QThread 被提前回收
_ACTIVE_CHECKERS = []


def parse_version_tuple(tag: str) -> tuple:
    """从 'V2.0' / 'v2.0.1' / '实时显示V1.9' 等标签提取可比较的数字版本元组。"""
    if not tag or not isinstance(tag, str):
        return ()
    match = re.search(r"(\d+(?:\.\d+)*)", tag)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer_version(latest_tag: str, current_ver: str = APP_VERSION) -> bool:
    """比较最新标签是否严格高于当前版本（自动对齐长度，如 2.0 与 2.0.1）。"""
    latest = parse_version_tuple(latest_tag)
    current = parse_version_tuple(current_ver)
    if not latest or not current:
        return False
    max_len = max(len(latest), len(current))
    latest_pad = latest + (0,) * (max_len - len(latest))
    current_pad = current + (0,) * (max_len - len(current))
    return latest_pad > current_pad


def parse_release_payload(payload: dict, current_ver: str = APP_VERSION) -> dict:
    """解析 GitHub Releases API 返回字典为统一结果结构。"""
    if not isinstance(payload, dict):
        return {"status": "error", "error": "返回数据格式异常"}

    tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
    if not tag:
        return {"status": "error", "error": "未找到有效版本标签"}

    release_url = str(payload.get("html_url") or GITHUB_RELEASES_URL).strip()
    notes = str(payload.get("body") or "").strip()
    if len(notes) > 360:
        notes = notes[:360].rstrip() + "..."

    if is_newer_version(tag, current_ver):
        return {
            "status": "update_available",
            "latest_version": tag,
            "current_version": current_ver,
            "release_url": release_url,
            "notes": notes,
        }
    return {
        "status": "up_to_date",
        "latest_version": tag,
        "current_version": current_ver,
        "release_url": release_url,
        "notes": "",
    }


def fetch_latest_release(api_url: str = GITHUB_LATEST_API_URL, timeout: float = 8.0) -> dict:
    """同步请求 GitHub Releases latest 接口并解析版本状态（供后台线程调用）。"""
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        return parse_release_payload(data, APP_VERSION)
    except urllib.error.HTTPError as e:
        log.warning("检查更新 HTTP 失败: %s", e)
        if e.code == 404:
            return {"status": "error", "error": "暂未在 GitHub Releases 找到已发布版本。"}
        if e.code == 403:
            return {"status": "error", "error": "GitHub API 访问频率受限，请稍后再试。"}
        return {"status": "error", "error": f"服务器返回错误状态 (HTTP {e.code})。"}
    except Exception as e:
        log.warning("检查更新网络异常: %s", e)
        return {"status": "error", "error": f"网络连接失败或超时：{e}"}


class UpdateCheckThread(QThread):
    """后台异步更新检查线程。"""

    check_finished = pyqtSignal(dict)

    def __init__(self, api_url: str = GITHUB_LATEST_API_URL, timeout: float = 8.0, parent=None):
        super().__init__(parent)
        self._api_url = api_url
        self._timeout = timeout

    def run(self):
        result = fetch_latest_release(self._api_url, self._timeout)
        self.check_finished.emit(result)


def _show_update_result_dialog(result: dict, parent=None):
    """向用户展示中文更新检查结果。"""
    status = result.get("status")
    if status == "update_available":
        latest = result.get("latest_version", "")
        url = result.get("release_url", GITHUB_RELEASES_URL)
        notes = result.get("notes", "")
        text = f"发现新版本 {latest}（当前版本 V{APP_VERSION}）。"
        if notes:
            text += f"\n\n更新摘要：\n{notes}"
        text += "\n\n是否立即打开浏览器前往下载页面？"
        reply = QMessageBox.question(
            parent,
            f"{APP_NAME} 检查更新",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Yes:
            webbrowser.open(url)
    elif status == "up_to_date":
        latest = result.get("latest_version", f"V{APP_VERSION}")
        QMessageBox.information(
            parent,
            f"{APP_NAME} 检查更新",
            f"当前已是最新版本（当前 V{APP_VERSION}，远程最新 {latest}）。",
        )
    else:
        err = result.get("error", "未知错误")
        reply = QMessageBox.warning(
            parent,
            f"{APP_NAME} 检查更新",
            f"检查更新失败：{err}\n\n是否打开 GitHub 发布页手动查看？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            webbrowser.open(GITHUB_RELEASES_URL)


def trigger_update_check(parent=None, on_done=None):
    """统一手动异步检查更新入口（避免重复并发触发多个请求）。"""
    if _ACTIVE_CHECKERS:
        return

    worker = UpdateCheckThread(parent=None)
    _ACTIVE_CHECKERS.append(worker)

    def _handle_finished(result: dict):
        if on_done is not None:
            on_done(result)
        else:
            _show_update_result_dialog(result, parent=parent)

    def _cleanup():
        if worker in _ACTIVE_CHECKERS:
            _ACTIVE_CHECKERS.remove(worker)
        worker.deleteLater()

    worker.check_finished.connect(_handle_finished)
    worker.finished.connect(_cleanup)
    worker.start()
