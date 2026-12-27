# -*- coding: utf-8 -*-
"""
TaskbarMonitor 全面回归与边界测试套件
覆盖 4 项修复及各类边界/并发场景：
1. 监控列显示/隐藏同步缩回与 sizeHint 精确一致（全 15 种组合 + transparent/capsule 切换 + 含 ℃ 字符）；
2. 双显卡 preferred_gpu="first" 选中非 NVIDIA 显卡时 NVML 隔离与同卡补采；
3. 左键拖动累积阈值判定（慢速微动/抖动过滤）、跨 DPI 下物理 Y 零漂移、Win10 40px/30px 任务栏高度防裁切；
4. MonitorWorker.run() 与 update_config()/stop() 并发唤醒零丢信号测试。
"""

import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication

import config
import main as app_main
import monitor
import taskbar_helper
import updater
import version
from ui_settings import SettingsDialog, build_settings_stylesheet
from ui_taskbar import PALETTES, TaskbarMonitorWidget, build_menu_stylesheet

_APP = QApplication.instance() or QApplication(sys.argv)


class DummyNvml:
    """模拟 NVML DLL 接口，用于双显卡补采隔离测试。"""

    def __init__(self, temp=67, gpu_util=88, mem_util=54):
        self.temp = temp
        self.gpu_util = gpu_util
        self.mem_util = mem_util
        self.calls = 0

    def nvmlDeviceGetTemperature(self, device, sensor_type, temp_ptr):
        self.calls += 1
        temp_ptr._obj.value = self.temp
        return 0

    def nvmlDeviceGetUtilizationRates(self, device, util_ptr):
        self.calls += 1
        util_ptr._obj.gpu = self.gpu_util
        util_ptr._obj.memory = self.mem_util
        return 0


class DummyLibreComp:
    """模拟 LibreHardwareMonitor 返回的 CPU 与多显卡数据。"""

    def __init__(self, cpu=None, gpu=None):
        self.cpu = cpu or {"Test CPU": {"Temperature": {"CPU Package": 45.0}}}
        self.gpu = gpu or {}


class TestLayoutAndTaskbarHeight(unittest.TestCase):
    """测试问题 1（窗口缩不回去 & 宽度偏差）与问题 3（Win10 40px 任务栏高度裁切）。"""

    def _make_widget(self, cfg_overrides=None, taskbar_h=48, dpi=1.0):
        cfg = config.DEFAULT_CONFIG.copy()
        if cfg_overrides:
            cfg.update(cfg_overrides)
        tray_rect = (0, round(1080 * dpi) - round(taskbar_h * dpi), round(1920 * dpi), round(1080 * dpi))
        notify_rect = (round(1700 * dpi), tray_rect[1], tray_rect[2], tray_rect[3])
        rebar_rect = (0, tray_rect[1], round(600 * dpi), tray_rect[3])

        with patch("taskbar_helper.get_taskbar_info", return_value=(12345, tray_rect, notify_rect, rebar_rect)):
            w = TaskbarMonitorWidget(initial_cfg=cfg)
            w._get_dpi_ratio = lambda: dpi
            w.update_layout_visibility()
            return w, (tray_rect, notify_rect, rebar_rect)

    def test_shrink_immediately_without_process_events(self):
        """从全开缩回仅保留网络列，必须在同步调用后立刻缩到精确 sizeHint 宽度。"""
        for bg_style in ("transparent", "capsule"):
            w, rects = self._make_widget({"bg_style": bg_style}, taskbar_h=48)
            full_hint = w.sizeHint()
            self.assertEqual(w.width(), full_hint.width())

            # 不调用 processEvents()，直接切换到仅显示网络列
            only_net = config.DEFAULT_CONFIG.copy()
            only_net["bg_style"] = bg_style
            for k in config.DISPLAY_KEYS:
                only_net[k] = (k == "show_net")
            with patch("taskbar_helper.get_taskbar_info", return_value=(12345, *rects)):
                w.on_settings_updated(only_net)

            self.assertLess(w.width(), full_hint.width(), f"{bg_style} 模式仅网络列应显著窄于全开宽度")
            self.assertEqual(w.width(), w.sizeHint().width())
            self.assertGreaterEqual(w.width(), 96 if bg_style == "transparent" else 98)
            w.close()

    def test_all_15_column_subsets_match_size_hint(self):
        """遍历全部 15 种监控列非空组合，验证 widget.width() 与 sizeHint().width() 完全一致。"""
        w, rects = self._make_widget({"bg_style": "transparent"}, taskbar_h=48)
        with patch("taskbar_helper.get_taskbar_info", return_value=(12345, *rects)):
            for mask in range(1, 32):
                cfg = config.DEFAULT_CONFIG.copy()
                for idx, key in enumerate(config.DISPLAY_KEYS):
                    cfg[key] = bool(mask & (1 << idx))
                w.on_settings_updated(cfg)
                self.assertEqual(w.width(), w.sizeHint().width(), f"mask={mask:05b} 宽度与 sizeHint 不符")
                self.assertLessEqual(w.sizeHint().height(), w.height())
        w.close()

    def test_win10_40px_and_30px_taskbar_no_clipping(self):
        """Win10 默认 40px 及小图标 30px 任务栏下（含 ℃ 字符），窗口与内容均不被裁切。"""
        for tb_h in (40, 30, 48):
            for bg_style in ("transparent", "capsule"):
                w, rects = self._make_widget({"bg_style": bg_style}, taskbar_h=tb_h)
                with patch("taskbar_helper.get_taskbar_info", return_value=(12345, *rects)):
                    w.show()
                    _APP.processEvents()
                    # 注入含 ℃ 的满字符指标（℃ 会触发字体回退微增行高）
                    m = monitor.SystemMetrics()
                    m.cpu_usage = 99.0
                    m.cpu_temp = 82.0
                    m.gpu_usage = 98.0
                    m.gpu_temp = 79.0
                    m.upload_speed = 12.3 * 1024 * 1024
                    m.download_speed = 45.6 * 1024 * 1024
                    m.disk_read_speed = 100 * 1024 * 1024
                    m.disk_write_speed = 50 * 1024 * 1024
                    m.ram_usage = 85.0
                    m.ram_used_gb = 27.2
                    w.update_metrics(m)
                    _APP.processEvents()

                    self.assertLessEqual(
                        w.height(),
                        tb_h,
                        f"taskbar={tb_h}px ({bg_style}) 下窗口高度 {w.height()} 超过任务栏高度",
                    )
                    self.assertLessEqual(
                        w.sizeHint().height(),
                        w.height(),
                        f"taskbar={tb_h}px ({bg_style}) 下内容最小高度 {w.sizeHint().height()} 超出窗口高度 {w.height()} 导致裁切",
                    )
                    for item in w.all_metric_items:
                        self.assertLessEqual(
                            item.lbl_value.sizeHint().height(),
                            item.height(),
                            f"taskbar={tb_h}px ({bg_style}) 下项 {item.lbl_title.text()} 文本高度 {item.lbl_value.sizeHint().height()} 被裁切 (item.height={item.height()})",
                        )
                w.close()

    def test_dynamic_taskbar_height_change_reapplies_density(self):
        """运行中任务栏逻辑高度从 48px 切换为 30px 再切回 40px 时，align_to_taskbar 应动态重算密度。"""
        rects_48 = ((0, 1032, 1920, 1080), (1700, 1032, 1920, 1080), (0, 1032, 600, 1080))
        rects_30 = ((0, 1050, 1920, 1080), (1700, 1050, 1920, 1080), (0, 1050, 600, 1080))
        rects_40 = ((0, 1040, 1920, 1080), (1700, 1040, 1920, 1080), (0, 1040, 600, 1080))

        cur_rects = [rects_48]
        with patch("taskbar_helper.get_taskbar_info", side_effect=lambda: (12345, *cur_rects[0])):
            w = TaskbarMonitorWidget(initial_cfg=config.DEFAULT_CONFIG.copy())
            w._get_dpi_ratio = lambda: 1.0
            w.show()
            _APP.processEvents()
            self.assertEqual(w.height(), 44)

            cur_rects[0] = rects_30
            w.align_to_taskbar()
            self.assertLessEqual(w.height(), 30)
            self.assertEqual(w._density_state[0], "ultra")

            cur_rects[0] = rects_40
            w.align_to_taskbar()
            self.assertEqual(w.height(), 38)
            self.assertEqual(w._density_state[0], "compact")
            w.close()


class TestDragThresholdAndCrossDpi(unittest.TestCase):
    """测试问题 3：左键微动阈值累计判断与跨 DPI 物理 Y 零漂移拖动。"""

    def test_slow_incremental_drag_exceeds_threshold_and_jitter_ignored(self):
        """连续每次 1px 慢速拖动累计超过阈值应判定为拖动；1-2px 抖动不应触发拖动。"""
        w = TaskbarMonitorWidget(initial_cfg=config.DEFAULT_CONFIG.copy())
        w.resize(300, 44)
        w.move(500, 1000)

        moves = []
        # 构造模拟物理矩形和游标（测试 1.5x DPI）
        dpi = 1.5
        w._get_dpi_ratio = lambda: dpi
        start_phys = (750, 1500, 1200, 1566)  # w=450, h=66

        def fake_move(hwnd, x, y, width, height):
            moves.append((x, y, width, height))

        with patch("ui_taskbar.get_cursor_phys_pos", return_value=None), \
             patch("ui_taskbar.get_window_phys_rect", return_value=start_phys), \
             patch("ui_taskbar.get_drag_phys_bounds", return_value=(800, 200, 1100)), \
             patch("ui_taskbar.move_window_phys", side_effect=fake_move), \
             patch("ui_taskbar.save_config"):

            # 1) 小抖动（2px）：不应触发拖动
            press = QMouseEvent(QMouseEvent.MouseButtonPress, QPoint(10, 10), QPoint(510, 1010), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            w.mousePressEvent(press)
            jitter = QMouseEvent(QMouseEvent.MouseMove, QPoint(12, 10), QPoint(512, 1010), Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
            w.mouseMoveEvent(jitter)
            self.assertFalse(w._has_dragged)
            self.assertEqual(len(moves), 0)

            # 2) 每次仅移动 1px（共 5 次），旧逻辑因步长 <=2 永远判 False；新逻辑从起点累计应判 True
            for step in range(3, 8):
                ev = QMouseEvent(QMouseEvent.MouseMove, QPoint(10 + step, 10), QPoint(510 + step, 1010), Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
                w.mouseMoveEvent(ev)

            self.assertTrue(w._has_dragged, "慢速累计拖动超过阈值应识别为拖动")
            self.assertGreater(len(moves), 0)
            # 校验跨 DPI 下 Y 与宽高严格锁定为按下瞬间的物理像素值
            for mx, my, mw, mh in moves:
                self.assertEqual(my, start_phys[1], "拖动期间物理 Y 坐标严禁漂移")
                self.assertEqual((mw, mh), (450, 66))

            # 释放并校验 offset_x 反算（假定新位置为 761）
            with patch("ui_taskbar.get_window_phys_rect", return_value=(761, 1500, 1211, 1566)):
                rel = QMouseEvent(QMouseEvent.MouseButtonRelease, QPoint(17, 10), QPoint(517, 1010), Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
                w.mouseReleaseEvent(rel)
            self.assertEqual(w.offset_x, round((761 - 800) / 1.5))

        w.close()

    def test_physical_cursor_cross_dpi_drag_and_rebar_clamp_roundtrip(self):
        """使用真实 Win32 物理光标路径在 1.25x/2.0x DPI 下拖动，验证物理 Y 不漂移且越过 ReBar 释放不回弹。"""
        for dpi in (1.25, 2.0):
            w = TaskbarMonitorWidget(initial_cfg=config.DEFAULT_CONFIG.copy())
            w._get_dpi_ratio = lambda d=dpi: d
            start_x = round(1000 * dpi)
            start_y = round(1036 * dpi)
            phys_w = round(383 * dpi)
            phys_h = round(44 * dpi)
            start_phys = (start_x, start_y, start_x + phys_w, start_y + phys_h)
            anchor_x = round(1010 * dpi)

            cursor_seq = iter([
                (start_x + 20, start_y + 10),         # press
                (start_x + 20 + round(2 * dpi), start_y + 10),  # 2*dpi 抖动 -> 不拖动
                (start_x + 20 - round(60 * dpi), start_y + 18), # 纵移+横移 -> 只横移，Y 不变
            ])
            moves = []

            with patch("ui_taskbar.get_cursor_phys_pos", side_effect=lambda: next(cursor_seq)), \
                 patch("ui_taskbar.get_window_phys_rect", return_value=start_phys), \
                 patch("ui_taskbar.get_drag_phys_bounds", return_value=(anchor_x, anchor_x + round(-800 * dpi), anchor_x + round(300 * dpi))), \
                 patch("ui_taskbar.move_window_phys", side_effect=lambda h, x, y, width, height: moves.append((x, y, width, height))), \
                 patch("ui_taskbar.save_config"):

                press = QMouseEvent(QMouseEvent.MouseButtonPress, QPoint(10, 10), QPoint(100, 100), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
                w.mousePressEvent(press)
                move1 = QMouseEvent(QMouseEvent.MouseMove, QPoint(12, 10), QPoint(102, 100), Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
                w.mouseMoveEvent(move1)
                self.assertFalse(w._has_dragged)
                self.assertEqual(len(moves), 0)

                move2 = QMouseEvent(QMouseEvent.MouseMove, QPoint(12, 10), QPoint(102, 100), Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
                w.mouseMoveEvent(move2)
                self.assertTrue(w._has_dragged)
                self.assertEqual(len(moves), 1)
                mx, my, mw, mh = moves[0]
                self.assertEqual(mx, start_x - round(60 * dpi))
                self.assertEqual(my, start_y)
                self.assertEqual((mw, mh), (phys_w, phys_h))

                with patch("ui_taskbar.get_window_phys_rect", return_value=(mx, start_y, mx + phys_w, start_y + phys_h)):
                    rel = QMouseEvent(QMouseEvent.MouseButtonRelease, QPoint(12, 10), QPoint(102, 100), Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
                    w.mouseReleaseEvent(rel)
                expected_offset = round((mx - anchor_x) / dpi)
                self.assertEqual(w.offset_x, expected_offset)

            w.close()

    def test_bg_style_toggle_and_last_item_guard(self):
        """切换 transparent/capsule 同步更新尺寸；快捷菜单禁止关闭最后一个显示项；设置全关自动兜底。"""
        w = TaskbarMonitorWidget(initial_cfg=config.DEFAULT_CONFIG.copy())
        with patch("ui_taskbar.save_config"):
            w._set_bg_style("transparent")
            trans_w = w.width()
            self.assertEqual(trans_w, w.sizeHint().width())
            self.assertGreaterEqual(trans_w, 383)
            w._set_bg_style("capsule")
            self.assertEqual(w.width(), trans_w + 2)

            # 只留 show_cpu 一项，尝试再取消应被拦截
            for k in ("show_net", "show_disk", "show_gpu", "show_ram"):
                w._toggle_display_item(k, False)
            self.assertTrue(w.cfg["show_cpu"])
            w._toggle_display_item("show_cpu", False)
            self.assertTrue(w.cfg["show_cpu"])
        w.close()

        dlg = SettingsDialog(current_cfg=config.DEFAULT_CONFIG.copy())
        for chk in (dlg.chk_net, dlg.chk_disk, dlg.chk_cpu, dlg.chk_gpu, dlg.chk_ram):
            chk.setChecked(False)
        collected = dlg._collect_current_config()
        self.assertTrue(any(collected[k] for k in config.DISPLAY_KEYS))
        dlg.close()


class TestMultiGpuNvmlIsolation(unittest.TestCase):
    """测试问题 2：双显卡 preferred_gpu='first' 选中非 NVIDIA 显卡时的 NVML 隔离。"""

    def test_first_mode_non_nvidia_not_overwritten_by_nvml(self):
        worker = monitor.MonitorWorker()
        worker.libre_comp = DummyLibreComp(
            gpu={
                "Intel(R) UHD Graphics 770": {"Load": {"GPU Core": 12.0}, "Temperature": {}},
                "NVIDIA GeForce RTX 4060": {"Load": {"GPU Core": 40.0, "GPU Memory": 30.0}, "Temperature": {"GPU Core": 55.0}},
            }
        )
        nvml = DummyNvml(temp=72, gpu_util=95, mem_util=60)
        worker._nvml = nvml
        worker.nvml_device = object()
        worker._nvml_gpu_name = "NVIDIA GeForce RTX 4060"

        m = monitor.SystemMetrics()
        worker._collect_hardware_temps(m, preferred_gpu="first")
        self.assertEqual(m.gpu_name, "Intel(R) UHD Graphics 770")
        self.assertEqual(m.gpu_usage, 12.0)
        self.assertEqual(m.gpu_temp, 0.0, "选中非 N 卡时不得写入独立 N 卡的温度")
        self.assertEqual(m.gpu_mem_usage, 0.0, "选中非 N 卡时不得写入独立 N 卡的显存利用率")
        self.assertEqual(nvml.calls, 0)

    def test_auto_mode_nvidia_supplemented_by_nvml(self):
        worker = monitor.MonitorWorker()
        worker.libre_comp = DummyLibreComp(
            gpu={
                "Intel(R) UHD Graphics 770": {"Load": {"GPU Core": 5.0}, "Temperature": {}},
                "NVIDIA GeForce RTX 4060": {"Load": {"GPU Core": 42.0}, "Temperature": {}},
            }
        )
        nvml = DummyNvml(temp=61, gpu_util=88, mem_util=35)
        worker._nvml = nvml
        worker.nvml_device = object()
        worker._nvml_gpu_name = "NVIDIA GeForce RTX 4060 Laptop GPU"

        m = monitor.SystemMetrics()
        worker._collect_hardware_temps(m, preferred_gpu="auto")
        self.assertEqual(m.gpu_name, "NVIDIA GeForce RTX 4060")
        self.assertEqual(m.gpu_usage, 42.0)  # 已有负载保留 LHM 值
        self.assertEqual(m.gpu_temp, 61.0)   # 缺失温度由同卡 NVML 补采
        self.assertEqual(m.gpu_mem_usage, 35.0)

    def test_matching_nvml_gpu_helper(self):
        self.assertTrue(monitor.is_matching_nvml_gpu("GPU", "NVIDIA GeForce RTX 4060"))
        self.assertTrue(monitor.is_matching_nvml_gpu("GeForce RTX 4060", "NVIDIA GeForce RTX 4060 Laptop GPU"))
        self.assertFalse(monitor.is_matching_nvml_gpu("Intel(R) UHD Graphics", "NVIDIA GeForce RTX 4060"))
        self.assertFalse(monitor.is_matching_nvml_gpu("AMD Radeon(TM) Graphics", "NVIDIA GeForce RTX 4060"))
        self.assertFalse(monitor.is_matching_nvml_gpu("NVIDIA GeForce RTX 4060 Ti", "NVIDIA GeForce RTX 4060"))


class TestMonitorWorkerConcurrency(unittest.TestCase):
    """测试问题 4：MonitorWorker.run() 与 update_config()/stop() 并发唤醒不丢信号。"""

    def test_update_config_during_collect_is_not_lost(self):
        """在 _collect_metrics() 执行期间调用 update_config(0.5s)，绝不能继续睡满旧的 5.0s。"""
        worker = monitor.MonitorWorker(interval=5.0)
        worker._init_hardware_probes = lambda: None
        worker._cleanup_hardware_probes = lambda: None

        collect_entered = threading.Event()
        allow_collect_exit = threading.Event()
        collect_times = []

        def fake_collect():
            collect_times.append(time.monotonic())
            if len(collect_times) == 1:
                collect_entered.set()
                allow_collect_exit.wait(timeout=2.0)
            return monitor.SystemMetrics()

        worker._collect_metrics = fake_collect
        worker.start()

        self.assertTrue(collect_entered.wait(timeout=2.0), "工作线程未进入首次采样")
        # 在首次采样尚未返回时将间隔改为 0.5s 并立刻放行采样
        worker.update_config({"refresh_interval": 0.5})
        allow_collect_exit.set()

        # 若发生丢唤醒竞态，线程会睡眠 5.0s；修复后应在 < 0.8s 内完成第 2 次和第 3 次采样
        deadline = time.monotonic() + 1.2
        while len(collect_times) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)

        t_stop = time.monotonic()
        worker.stop()
        stop_cost = time.monotonic() - t_stop

        self.assertGreaterEqual(len(collect_times), 3, f"并发更新间隔后未及时唤醒，仅采集 {len(collect_times)} 次")
        self.assertLess(stop_cost, 0.3, f"stop() 停止过慢: {stop_cost:.3f}s")

    def test_update_interval_and_gpu_while_sleeping_wakes_immediately(self):
        """线程在 wait_for(5.0s) 睡眠中收到 update_config，应在 <0.25s 内立刻唤醒采样。"""
        worker = monitor.MonitorWorker(interval=5.0, preferred_gpu="auto")
        worker._init_hardware_probes = lambda: None
        worker._cleanup_hardware_probes = lambda: None

        collect_count = 0
        first_done = threading.Event()
        second_done = threading.Event()
        third_done = threading.Event()

        def fake_collect():
            nonlocal collect_count
            collect_count += 1
            if collect_count == 1:
                first_done.set()
            elif collect_count == 2:
                second_done.set()
            elif collect_count >= 3:
                third_done.set()
            return monitor.SystemMetrics()

        worker._collect_metrics = fake_collect
        worker.start()

        self.assertTrue(first_done.wait(timeout=1.0))
        time.sleep(0.08)  # 确保已进入 wait_for(5.0s)
        t0 = time.monotonic()
        worker.update_config({"preferred_gpu": "first"})
        self.assertTrue(second_done.wait(timeout=0.3), "切换 preferred_gpu 未能立即唤醒线程")
        self.assertLess(time.monotonic() - t0, 0.3)

        time.sleep(0.08)
        t1 = time.monotonic()
        worker.update_config({"refresh_interval": 0.5})
        self.assertTrue(third_done.wait(timeout=0.3), "缩短 refresh_interval 未能立即唤醒线程")
        self.assertLess(time.monotonic() - t1, 0.3)

        worker.stop()

    def test_taskbar_helper_geometry_edge_cases(self):
        """验证 get_taskbar_logical_height 与竖向任务栏 / Win10 40px 居中计算。"""
        with patch("taskbar_helper.get_taskbar_info", return_value=(1, (0, 1560, 2560, 1620), None, None)):
            self.assertEqual(taskbar_helper.get_taskbar_logical_height(1.5), 40)
        with patch("taskbar_helper.get_taskbar_info", return_value=(1, (0, 0, 62, 1080), None, None)):
            self.assertEqual(taskbar_helper.get_taskbar_logical_height(1.0), 48)
        with patch("taskbar_helper.get_taskbar_info", return_value=(0, None, None, None)):
            self.assertEqual(taskbar_helper.get_taskbar_logical_height(1.0), 48)

        # Win10 40px 任务栏下 38px 窗口应垂直居中 (y = 1040 + (40 - 38) // 2 = 1041)
        rect = taskbar_helper.compute_aligned_phys_rect(
            tray_rect=(0, 1040, 1920, 1080),
            notify_rect=(1700, 1040, 1920, 1080),
            rebar_rect=(0, 1040, 600, 1080),
            phys_widget_w=383,
            phys_widget_h=38,
            phys_offset_x=-4,
            dpi_ratio=1.0,
        )
        self.assertEqual(rect[1], 1041)
        self.assertEqual(rect[3], 38)

    def test_round_phys_half_up_and_intel_arc_tm_gpu(self):
        """验证 round_phys 与 Qt qRound 一致的半入取整，以及 Intel Arc(TM) 独显识别。"""
        self.assertEqual(taskbar_helper.round_phys(574.5), 575)
        self.assertEqual(taskbar_helper.round_phys(-154.5), -155)
        self.assertEqual(taskbar_helper.round_phys(103.5), 104)

        picked, _ = monitor.select_primary_gpu(
            {
                "Intel(R) UHD Graphics 770": {"Load": {"GPU Core": 5.0}},
                "Intel(R) Arc(TM) A770 Graphics": {"Load": {"GPU Core": 40.0}},
            },
            preferred_mode="auto",
        )
        self.assertEqual(picked, "Intel(R) Arc(TM) A770 Graphics")

    def test_drag_return_to_exact_press_pixel_stays_in_physical_mode(self):
        """拖动离开原点后再拖回按下时的精确物理坐标，应恢复到 start_x 而非回退到有偏差的 qt_delta。"""
        w = TaskbarMonitorWidget(initial_cfg=config.DEFAULT_CONFIG.copy())
        w._get_dpi_ratio = lambda: 1.5
        start_phys = (1000, 1500, 1575, 1566)
        press_cur = (1020, 1510)
        moved_cur = (960, 1515)
        back_cur = (1020, 1510)
        cursors = iter([press_cur, moved_cur, back_cur])
        moves = []

        with patch("ui_taskbar.get_cursor_phys_pos", side_effect=lambda: next(cursors)), \
             patch("ui_taskbar.get_window_phys_rect", return_value=start_phys), \
             patch("ui_taskbar.get_drag_phys_bounds", return_value=(1006, 200, 1400)), \
             patch("ui_taskbar.move_window_phys", side_effect=lambda h, x, y, width, height: moves.append((x, y, width, height))):
            w.mousePressEvent(QMouseEvent(QMouseEvent.MouseButtonPress, QPoint(20, 10), QPoint(100, 100), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            w.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPoint(-20, 12), QPoint(60, 102), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
            self.assertTrue(w._has_dragged)
            self.assertEqual(moves[-1][0], 940)

            # 即使此时传入非零 qt_delta（模拟坐标量化差），因已处于物理拖动模式且光标回到按下点，dx_phys 必须为 0
            w.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPoint(21, 10), QPoint(101, 100), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
            self.assertEqual(moves[-1][0], 1000)
            self.assertEqual(moves[-1][1], 1500)
        w.close()


class TestLeftDockPosition(unittest.TestCase):
    """测试“移动到任务栏最左边”双锚点定位、开始按钮智能避让、拖拽与 UI 联动。"""

    def test_config_dock_position_and_offset_bounds(self):
        """验证 dock_position 白名单、默认值兼容及 offset_x [-800, 800] 边界。"""
        cfg_default = config.sanitize_config({})
        self.assertEqual(cfg_default["dock_position"], "right")
        self.assertEqual(cfg_default["offset_x"], -4)

        cfg_left = config.sanitize_config({"dock_position": "left", "offset_x": 650})
        self.assertEqual(cfg_left["dock_position"], "left")
        self.assertEqual(cfg_left["offset_x"], 650)

        cfg_invalid = config.sanitize_config({"dock_position": "center", "offset_x": 1200})
        self.assertEqual(cfg_invalid["dock_position"], "right")
        self.assertEqual(cfg_invalid["offset_x"], 800)

        cfg_low = config.sanitize_config({"dock_position": "left", "offset_x": -1200})
        self.assertEqual(cfg_low["offset_x"], -800)

    def test_win11_centered_taskbar_docks_flush_left_across_dpi(self):
        """Win11 居中任务栏（Start 在屏幕中央）应贴紧物理最左边缘，不受 Start 与 ReBar 影响。"""
        for dpi in (1.0, 1.25, 1.5):
            w_screen = round(1920 * dpi)
            h_screen = round(1080 * dpi)
            tb_h = round(48 * dpi)
            tray_rect = (0, h_screen - tb_h, w_screen, h_screen)
            notify_rect = (round(1700 * dpi), h_screen - tb_h, w_screen, h_screen)
            rebar_rect = (round(680 * dpi), h_screen - tb_h, round(1240 * dpi), h_screen)
            centered_start = (round(640 * dpi), h_screen - tb_h, round(688 * dpi), h_screen)
            safe_margin = max(4, taskbar_helper.round_phys(8 * dpi))

            rect = taskbar_helper.compute_aligned_phys_rect(
                tray_rect=tray_rect,
                notify_rect=notify_rect,
                rebar_rect=rebar_rect,
                phys_widget_w=taskbar_helper.round_phys(380 * dpi),
                phys_widget_h=taskbar_helper.round_phys(44 * dpi),
                phys_offset_x=0,
                dpi_ratio=dpi,
                dock_position="left",
                start_rect=centered_start,
            )
            self.assertEqual(rect[0], safe_margin, f"dpi={dpi} 时应紧贴物理最左 {safe_margin}")

    def test_win10_left_start_button_smart_avoidance(self):
        """Win10 / Win11 靠左任务栏下检测到左置 Start 按钮，应自动停靠在其右侧；竖向任务栏避让顶部 Start。"""
        dpi = 1.5
        tray_rect = (0, 1560, 2880, 1620)
        notify_rect = (2550, 1560, 2880, 1620)
        rebar_rect = (72, 1560, 1200, 1620)
        left_start = (0, 1560, 72, 1620)
        safe_margin = taskbar_helper.round_phys(8 * dpi)

        rect = taskbar_helper.compute_aligned_phys_rect(
            tray_rect=tray_rect,
            notify_rect=notify_rect,
            rebar_rect=rebar_rect,
            phys_widget_w=570,
            phys_widget_h=57,
            phys_offset_x=0,
            dpi_ratio=dpi,
            dock_position="left",
            start_rect=left_start,
        )
        self.assertEqual(rect[0], 72 + safe_margin)

        # 竖向任务栏兜底：Start 位于顶部 (0, 0, 62, 48)
        v_rect = taskbar_helper.compute_aligned_phys_rect(
            tray_rect=(0, 0, 62, 1080),
            notify_rect=(0, 920, 62, 1080),
            rebar_rect=(0, 48, 62, 920),
            phys_widget_w=56,
            phys_widget_h=44,
            phys_offset_x=0,
            dpi_ratio=1.0,
            dock_position="left",
            start_rect=(0, 0, 62, 48),
        )
        self.assertEqual(v_rect[1], 48 + 8)

    def test_left_dock_column_toggle_keeps_left_edge_pinned(self):
        """左停靠模式下增减监控列改变宽度时，窗口物理左边缘 X 坐标必须保持纹丝不动。"""
        tray_rect = (0, 1032, 1920, 1080)
        notify_rect = (1700, 1032, 1920, 1080)
        rebar_rect = (700, 1032, 1200, 1080)
        centered_start = (650, 1032, 698, 1080)
        moves = []

        def fake_move(hwnd, x, y, width, height):
            moves.append((x, y, width, height))

        with patch("taskbar_helper.get_taskbar_info", return_value=(12345, tray_rect, notify_rect, rebar_rect)), \
             patch("taskbar_helper.get_start_button_rect", return_value=centered_start), \
             patch("ui_taskbar.move_window_phys", side_effect=fake_move), \
             patch("ui_taskbar.save_config"):
            cfg = config.DEFAULT_CONFIG.copy()
            cfg["dock_position"] = "left"
            cfg["offset_x"] = 0
            w = TaskbarMonitorWidget(initial_cfg=cfg)
            w._get_dpi_ratio = lambda: 1.0
            w._shown_once = True
            w.show()
            _APP.processEvents()
            w.align_to_taskbar()
            first_x, _, first_w, _ = moves[-1]
            self.assertEqual(first_x, 8)

            # 取消勾选多项，宽度明显变窄，但左边缘必须仍是 8
            narrow_cfg = cfg.copy()
            narrow_cfg["show_disk"] = False
            narrow_cfg["show_gpu"] = False
            narrow_cfg["show_ram"] = False
            w.on_settings_updated(narrow_cfg)
            w.align_to_taskbar()
            second_x, _, second_w, _ = moves[-1]
            self.assertLess(second_w, first_w)
            self.assertEqual(second_x, 8)
            w.close()

    def test_left_dock_drag_positive_offset_and_ui_switching(self):
        """测试左停靠下向右拖动持久化正 offset_x、快捷方法切换以及设置弹窗联动。"""
        tray_rect = (0, 1032, 1920, 1080)
        notify_rect = (1700, 1032, 1920, 1080)
        rebar_rect = (700, 1032, 1200, 1080)
        centered_start = (650, 1032, 698, 1080)
        emitted = []

        with patch("taskbar_helper.get_taskbar_info", return_value=(12345, tray_rect, notify_rect, rebar_rect)), \
             patch("taskbar_helper.get_start_button_rect", return_value=centered_start), \
             patch("ui_taskbar.save_config"), \
             patch("ui_settings.save_config"):
            w = TaskbarMonitorWidget(initial_cfg=config.DEFAULT_CONFIG.copy())
            w._get_dpi_ratio = lambda: 1.0
            w.config_changed.connect(emitted.append)

            # 1) 调用快捷方法移至最左
            w.dock_to_taskbar_left()
            self.assertEqual(w.dock_position, "left")
            self.assertEqual(w.offset_x, 0)
            self.assertEqual(emitted[-1]["dock_position"], "left")

            # 2) 左停靠模式下向右拖动 180px -> 释放后 offset_x 应为 180
            start_phys = (8, 1034, 388, 1078)
            cursors = iter([(20, 1044), (200, 1044)])
            with patch("ui_taskbar.get_cursor_phys_pos", side_effect=lambda: next(cursors)), \
                 patch("ui_taskbar.get_window_phys_rect", return_value=start_phys), \
                 patch("ui_taskbar.move_window_phys"):
                w.mousePressEvent(QMouseEvent(QMouseEvent.MouseButtonPress, QPoint(12, 10), QPoint(20, 1044), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                w.mouseMoveEvent(QMouseEvent(QMouseEvent.MouseMove, QPoint(192, 10), QPoint(200, 1044), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
                self.assertTrue(w._has_dragged)
                with patch("ui_taskbar.get_window_phys_rect", return_value=(188, 1034, 568, 1078)):
                    w.mouseReleaseEvent(QMouseEvent(QMouseEvent.MouseButtonRelease, QPoint(192, 10), QPoint(200, 1044), Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
            self.assertEqual(w.dock_position, "left")
            self.assertEqual(w.offset_x, 180)

            # 3) 打开设置弹窗时应保留已有 offset_x=180；切回右侧自动重置为 -4；点“移至最左”切回 left/0
            dlg = SettingsDialog(current_cfg=w.cfg)
            self.assertEqual(dlg.cmb_dock.currentData(), "left")
            self.assertEqual(dlg.spn_offset.value(), 180)
            dlg.cmb_dock.setCurrentIndex(dlg.cmb_dock.findData("right"))
            self.assertEqual(dlg.spn_offset.value(), -4)
            dlg.btn_dock_left.click()
            self.assertEqual(dlg.cmb_dock.currentData(), "left")
            self.assertEqual(dlg.spn_offset.value(), 0)
            collected = dlg._collect_current_config()
            self.assertEqual(collected["dock_position"], "left")
            self.assertEqual(collected["offset_x"], 0)
            dlg.close()

            # 4) 切回右侧托盘基准
            w.reset_align_to_taskbar()
            self.assertEqual(w.dock_position, "right")
            self.assertEqual(w.offset_x, -4)
            w.close()


class TestV20Optimizations(unittest.TestCase):
    """测试 V2.0 优化项：新配置校验、动态槽宽与字体缩放、高温阈值、深浅色样式、更新检查及互斥锁提权。"""

    def test_config_temp_warn_and_font_scale(self):
        """验证 temp_warn_threshold 与 font_scale 的默认值、边界钳制与白名单吸附。"""
        cfg_def = config.sanitize_config({})
        self.assertEqual(cfg_def["temp_warn_threshold"], 75)
        self.assertEqual(cfg_def["font_scale"], 1.0)

        cfg_clamp = config.sanitize_config({"temp_warn_threshold": 150, "font_scale": 1.18})
        self.assertEqual(cfg_clamp["temp_warn_threshold"], 100)
        self.assertEqual(cfg_clamp["font_scale"], 1.2)

        cfg_low = config.sanitize_config({"temp_warn_threshold": 20, "font_scale": 0.5})
        self.assertEqual(cfg_low["temp_warn_threshold"], 50)
        self.assertEqual(cfg_low["font_scale"], 0.9)

        cfg_bad = config.sanitize_config({"temp_warn_threshold": "abc", "font_scale": "xyz"})
        self.assertEqual(cfg_bad["temp_warn_threshold"], 75)
        self.assertEqual(cfg_bad["font_scale"], 1.0)

    def test_dynamic_slot_widths_fit_extremes_and_scale(self):
        """验证 QFontMetrics 分级定宽槽位容纳极端数值且随 font_scale 缩放不抖动。"""
        tray_rect = (0, 1032, 1920, 1080)
        notify_rect = (1700, 1032, 1920, 1080)
        rebar_rect = (0, 1032, 600, 1080)

        with patch("taskbar_helper.get_taskbar_info", return_value=(12345, tray_rect, notify_rect, rebar_rect)):
            cfg_10 = config.DEFAULT_CONFIG.copy()
            cfg_10["font_scale"] = 1.0
            w = TaskbarMonitorWidget(initial_cfg=cfg_10)
            w._get_dpi_ratio = lambda: 1.0
            w.update_layout_visibility()
            width_10 = w.width()
            net_w_10 = w.net_col_widget.width()
            chip_w_10 = w.chip_col_widget.width()

            # 注入极端大数值不应触发窗口宽度跳动
            m = monitor.SystemMetrics()
            m.upload_speed = 999.9 * 1024 * 1024
            m.download_speed = 999.9 * 1024 * 1024
            m.disk_read_speed = 999.9 * 1024 * 1024
            m.disk_write_speed = 999.9 * 1024 * 1024
            m.cpu_usage = 100.0
            m.cpu_temp = 99.0
            m.gpu_usage = 100.0
            m.gpu_temp = 99.0
            m.ram_usage = 99.0
            m.ram_used_gb = 128.4
            w.show()
            w.update_metrics(m)
            _APP.processEvents()
            self.assertEqual(w.width(), width_10, "运行时更新极端数值不应导致窗口宽度抖动")
            self.assertGreaterEqual(
                w.net_col_widget.width(),
                w.item_upload.lbl_title.width() + 4 + w._measure_font_metrics(12).horizontalAdvance("999.9 MB/s"),
            )
            self.assertGreaterEqual(
                w.chip_col_widget.width(),
                w.item_cpu.lbl_title.width() + 4 + w._measure_font_metrics(12).horizontalAdvance("100% 99℃"),
            )

            # 切换 font_scale=1.2 后，列宽应等比变宽
            cfg_12 = cfg_10.copy()
            cfg_12["font_scale"] = 1.2
            w.on_settings_updated(cfg_12)
            self.assertGreater(w.net_col_widget.width(), net_w_10)
            self.assertGreater(w.chip_col_widget.width(), chip_w_10)
            self.assertEqual(w.width(), w.sizeHint().width())
            w.close()

    def test_custom_temp_warn_threshold(self):
        """验证自定义高温告警阈值实时决定 CPU/GPU 是否切换为 hot 颜色。"""
        cfg = config.DEFAULT_CONFIG.copy()
        cfg["theme_mode"] = "dark"
        cfg["temp_warn_threshold"] = 60
        w = TaskbarMonitorWidget(initial_cfg=cfg)
        w.show()

        m = monitor.SystemMetrics()
        m.cpu_usage = 50.0
        m.cpu_temp = 62.0
        m.gpu_usage = 40.0
        m.gpu_temp = 58.0
        w.update_metrics(m)
        self.assertEqual(w.item_cpu._last_value_color, PALETTES["dark"]["cpu_hot"])
        self.assertEqual(w.item_gpu._last_value_color, PALETTES["dark"]["gpu"])
        w.close()

    def test_light_and_dark_stylesheets_and_settings_controls(self):
        """验证菜单与设置弹窗深浅色样式区分，及设置弹窗新控件正确读取/回填。"""
        dark_menu = build_menu_stylesheet("dark")
        light_menu = build_menu_stylesheet("light")
        self.assertIn("#202024", dark_menu)
        self.assertIn("#f8fafc", light_menu)

        dark_dlg = build_settings_stylesheet("dark")
        light_dlg = build_settings_stylesheet("light")
        self.assertIn("#202024", dark_dlg)
        self.assertIn("#f1f5f9", light_dlg)

        cfg = config.DEFAULT_CONFIG.copy()
        cfg["theme_mode"] = "light"
        cfg["font_scale"] = 1.1
        cfg["temp_warn_threshold"] = 82
        dlg = SettingsDialog(current_cfg=cfg)
        self.assertEqual(dlg._active_palette_key, "light")
        self.assertEqual(dlg.cmb_font_scale.currentData(), 1.1)
        self.assertEqual(dlg.spn_temp_warn.value(), 82)
        collected = dlg._collect_current_config()
        self.assertEqual(collected["font_scale"], 1.1)
        self.assertEqual(collected["temp_warn_threshold"], 82)

        # 回填默认配置不写盘
        dlg.apply_config_to_widgets(config.DEFAULT_CONFIG)
        self.assertEqual(dlg.cmb_font_scale.currentData(), 1.0)
        self.assertEqual(dlg.spn_temp_warn.value(), 75)
        dlg.close()

    def test_version_and_updater_parsing(self):
        """验证单一版本源与 GitHub Releases 版本标签解析、比较及响应结构。"""
        self.assertEqual(updater.parse_version_tuple("V1.9"), (1, 9))
        self.assertEqual(updater.parse_version_tuple("实时显示V2.0.1"), (2, 0, 1))
        self.assertTrue(updater.is_newer_version("V2.1", "2.0"))
        self.assertTrue(updater.is_newer_version("v2.0.1", "2.0"))
        self.assertFalse(updater.is_newer_version("V2.0", "2.0"))
        self.assertFalse(updater.is_newer_version("V1.9", "2.0"))
        self.assertTrue(bool(version.APP_VERSION))

        newer = updater.parse_release_payload(
            {"tag_name": "V9.9", "html_url": "https://example.com/r", "body": "更新说明"},
            current_ver="2.0",
        )
        self.assertEqual(newer["status"], "update_available")
        self.assertEqual(newer["latest_version"], "V9.9")

        same = updater.parse_release_payload({"tag_name": "V2.0"}, current_ver="2.0")
        self.assertEqual(same["status"], "up_to_date")

        bad = updater.parse_release_payload({}, current_ver="2.0")
        self.assertEqual(bad["status"], "error")

    def test_relaunch_with_mutex_flow(self):
        """验证提权重启先释放互斥锁；成功则退出旧实例，失败/取消 UAC 则原地重建锁。"""
        events_ok = []
        ok = app_main.perform_relaunch_with_mutex(
            release_fn=lambda: events_ok.append("release"),
            launch_fn=lambda: (events_ok.append("launch"), True)[1],
            reacquire_fn=lambda: events_ok.append("reacquire"),
            quit_fn=lambda: events_ok.append("quit"),
            on_failed=lambda: events_ok.append("failed"),
        )
        self.assertTrue(ok)
        self.assertEqual(events_ok, ["release", "launch", "quit"])

        events_cancel = []
        cancelled = app_main.perform_relaunch_with_mutex(
            release_fn=lambda: events_cancel.append("release"),
            launch_fn=lambda: (events_cancel.append("launch"), False)[1],
            reacquire_fn=lambda: events_cancel.append("reacquire"),
            quit_fn=lambda: events_cancel.append("quit"),
            on_failed=lambda: events_cancel.append("failed"),
        )
        self.assertFalse(cancelled)
        self.assertEqual(events_cancel, ["release", "launch", "reacquire", "failed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
