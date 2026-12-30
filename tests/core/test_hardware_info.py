"""硬件环境信息契约测试 — 平台解析与「当前执行环境」集成。

守护系统提示词「当前执行环境」新增的 CPU / GPU / 内存 / 硬盘 / 屏幕 5 行：

  - 各平台解析函数（/proc/cpuinfo、/proc/meminfo、lspci -mm、
    system_profiler、xrandr）对样例文本的解析结果；
  - 字节格式化边界（B / KB / MB / GB / TB，去多余 ``.0``）；
  - env_info.build_environment_info 集成：5 行存在且位于「操作系统」之后、
    「主机名」之前；
  - 进程内缓存：重复调用不重复探测，clear_cache 后可重新探测；
  - 探测失败 / 抛异常时返回 ``unknown``（不阻断提词构建）。
"""

from __future__ import annotations

import pytest

from src.prompt_builder import env_info, hardware_info


@pytest.fixture(autouse=True)
def _reset_cache():
    hardware_info.clear_cache()
    yield
    hardware_info.clear_cache()


class TestFormatBytes:
    def test_zero_and_negative(self):
        assert hardware_info._format_bytes(0) == ""
        assert hardware_info._format_bytes(-1) == ""

    def test_units(self):
        assert hardware_info._format_bytes(512) == "512 B"
        assert hardware_info._format_bytes(1024) == "1 KB"
        assert hardware_info._format_bytes(1536) == "1.5 KB"
        assert hardware_info._format_bytes(1024 ** 3) == "1 GB"
        assert hardware_info._format_bytes(16388116480) == "15.3 GB"
        assert hardware_info._format_bytes(366169239552) == "341 GB"


class TestParseCpuinfo:
    def test_x86_multi_core(self):
        text = (
            "processor\t: 0\n"
            "model name\t: AMD Ryzen 9 6900HX with Radeon Graphics\n"
            "physical id\t: 0\n"
            "core id\t\t: 0\n"
            "cpu cores\t: 16\n"
            "\n"
            "processor\t: 1\n"
            "model name\t: AMD Ryzen 9 6900HX with Radeon Graphics\n"
            "physical id\t: 0\n"
            "core id\t\t: 1\n"
            "cpu cores\t: 16\n"
            "\n"
            "processor\t: 2\n"
            "model name\t: AMD Ryzen 9 6900HX with Radeon Graphics\n"
            "physical id\t: 0\n"
            "core id\t\t: 0\n"
            "cpu cores\t: 16\n"
            "\n"
            "processor\t: 3\n"
            "model name\t: AMD Ryzen 9 6900HX with Radeon Graphics\n"
            "physical id\t: 0\n"
            "core id\t\t: 1\n"
            "cpu cores\t: 16\n"
        )
        assert hardware_info._parse_cpuinfo(text) == (
            "AMD Ryzen 9 6900HX with Radeon Graphics",
            2,
            4,
        )

    def test_no_blank_line_between_records(self):
        text = (
            "processor\t: 0\nmodel name\t: Tiny CPU\ncore id\t\t: 0\n"
            "processor\t: 1\nmodel name\t: Tiny CPU\ncore id\t\t: 1\n"
        )
        assert hardware_info._parse_cpuinfo(text) == ("Tiny CPU", 2, 2)

    def test_arm_without_core_id(self):
        text = (
            "processor\t: 0\n"
            "BogoMIPS\t: 48.00\n"
            "Processor\t: AArch64 Processor rev 4 (aarch64)\n"
            "\n"
            "processor\t: 1\n"
            "BogoMIPS\t: 48.00\n"
            "Processor\t: AArch64 Processor rev 4 (aarch64)\n"
        )
        model, physical, logical = hardware_info._parse_cpuinfo(text)
        assert model == "AArch64 Processor rev 4 (aarch64)"
        assert physical is None
        assert logical == 2

    def test_empty_text(self):
        assert hardware_info._parse_cpuinfo("") == ("", None, None)


class TestParseMemory:
    def test_meminfo_total(self):
        text = "MemTotal:       16004020 kB\nMemFree:         5329368 kB\n"
        assert hardware_info._parse_meminfo_total(text) == 16004020 * 1024

    def test_meminfo_missing_or_invalid(self):
        assert hardware_info._parse_meminfo_total("MemFree: 1 kB\n") == 0
        assert hardware_info._parse_meminfo_total("MemTotal: not-a-number kB\n") == 0


class TestParseGpu:
    def test_lspci_mm(self):
        text = (
            '01:00.0 "VGA compatible controller" "NVIDIA Corporation" '
            '"GA106M [GeForce RTX 3060 Mobile / Max-Q]" -ra0 -progif 0\n'
            '00:02.0 "VGA compatible controller" "Intel Corporation" '
            '"Alder Lake-P Integrated Graphics Controller" -r0c\n'
            '00:1f.3 "Audio device" "Intel Corporation" '
            '"Alder Lake PCH-P High Definition Audio Controller" -r01\n'
        )
        gpus = hardware_info._parse_lspci_mm(text)
        assert gpus == [
            "NVIDIA Corporation GA106M [GeForce RTX 3060 Mobile / Max-Q]",
            "Intel Corporation Alder Lake-P Integrated Graphics Controller",
        ]

    def test_lspci_mm_no_gpu(self):
        text = '00:00.0 "Host bridge" "Intel Corporation" "440FX" -r02\n'
        assert hardware_info._parse_lspci_mm(text) == []

    def test_system_profiler(self):
        text = (
            "Graphics/Displays:\n"
            "\n"
            "    Apple M1:\n"
            "\n"
            "      Chipset Model: Apple M1\n"
            "      Type: GPU\n"
            "      Displays:\n"
            "        Color LCD:\n"
            "          Resolution: 2560 x 1600 Retina\n"
            "          UI Looks like: 1280 x 800\n"
        )
        gpus, screen = hardware_info._parse_system_profiler(text)
        assert gpus == ["Apple M1"]
        assert screen == "2560x1600"

    def test_system_profiler_legacy_chip(self):
        text = "        Chip: Intel Iris Plus Graphics\n        Resolution: 1920 x 1080\n"
        gpus, screen = hardware_info._parse_system_profiler(text)
        assert gpus == ["Intel Iris Plus Graphics"]
        assert screen == "1920x1080"


class TestParseScreen:
    def test_xrandr(self):
        text = (
            "Screen 0: minimum 8 x 8, current 1920 x 1080, maximum 32767 x 32767\n"
            "eDP1 connected 1920x1080+0+0\n"
        )
        assert hardware_info._parse_xrandr(text) == "1920x1080"

    def test_xrandr_missing(self):
        assert hardware_info._parse_xrandr("eDP1 connected 1920x1080+0+0\n") == ""


class TestCacheAndFallback:
    def test_detect_caches_result(self, monkeypatch):
        calls = []

        def producer():
            calls.append(1)
            return "Test CPU"

        monkeypatch.setattr(hardware_info, "_cpu_text", producer)
        assert hardware_info.detect_cpu() == "Test CPU"
        assert hardware_info.detect_cpu() == "Test CPU"
        assert len(calls) == 1
        hardware_info.clear_cache()
        hardware_info.detect_cpu()
        assert len(calls) == 2

    def test_empty_detection_returns_unknown(self, monkeypatch):
        monkeypatch.setattr(hardware_info, "_cpu_text", lambda: "")
        assert hardware_info.detect_cpu() == "unknown"

    def test_exception_returns_unknown(self, monkeypatch):
        def boom():
            raise RuntimeError("probe failed")

        monkeypatch.setattr(hardware_info, "_gpu_text", boom)
        assert hardware_info.detect_gpu() == "unknown"


class TestEnvironmentInfoIntegration:
    def _patch_detectors(self, monkeypatch):
        monkeypatch.setattr(env_info, "detect_command_line", lambda with_version=False: "bash 5.2 (Cygwin)")
        monkeypatch.setattr(env_info, "detect_gui_program", lambda with_version=False: "mintty 2.9.6")
        monkeypatch.setattr(env_info, "detect_cpu", lambda: "Test CPU (8 核 16 线程)")
        monkeypatch.setattr(env_info, "detect_gpu", lambda: "Test GPU")
        monkeypatch.setattr(env_info, "detect_memory_total", lambda: "15.3 GB")
        monkeypatch.setattr(env_info, "detect_disk", lambda: "341 GB 总，110 GB 可用")
        monkeypatch.setattr(env_info, "detect_screen", lambda: "1920x1080")

    def test_new_lines_present_and_ordered(self, monkeypatch):
        self._patch_detectors(monkeypatch)
        lines = env_info.build_environment_info("/tmp").splitlines()
        labels = ["- 操作系统:", "- CPU:", "- GPU:", "- 内存:", "- 硬盘:", "- 屏幕:", "- 主机名:"]
        positions = [next(i for i, line in enumerate(lines) if line.startswith(label)) for label in labels]
        assert positions == sorted(positions)
        assert "- CPU: Test CPU (8 核 16 线程)" in lines
        assert "- GPU: Test GPU" in lines
        assert "- 内存: 15.3 GB" in lines
        assert "- 硬盘: 341 GB 总，110 GB 可用" in lines
        assert "- 屏幕: 1920x1080" in lines

    def test_unknown_lines_still_present(self, monkeypatch):
        self._patch_detectors(monkeypatch)
        for name in ("detect_cpu", "detect_gpu", "detect_memory_total", "detect_disk", "detect_screen"):
            monkeypatch.setattr(env_info, name, lambda: "unknown")
        lines = env_info.build_environment_info("/tmp").splitlines()
        assert "- CPU: unknown" in lines
        assert "- 屏幕: unknown" in lines


def test_real_detection_smoke():
    """真实环境冒烟：CPU / 内存 / 硬盘探测必须返回非空字符串（不依赖 psutil）。"""
    for detector in (
        hardware_info.detect_cpu,
        hardware_info.detect_memory_total,
        hardware_info.detect_disk,
    ):
        value = detector()
        assert isinstance(value, str) and value
