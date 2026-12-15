"""启动入口参数与局域网地址处理测试。"""

from __future__ import annotations

import argparse

import pytest

from product_service.__main__ import _candidate_ports, _valid_port


def test_cli_port_validator_rejects_invalid_values():
    """命令行端口必须在 1–65535，避免非法值静默回退到其他端口。"""

    assert _valid_port("18080") == 18080
    with pytest.raises(argparse.ArgumentTypeError):
        _valid_port("0")
    with pytest.raises(argparse.ArgumentTypeError):
        _valid_port("65536")
    with pytest.raises(argparse.ArgumentTypeError):
        _valid_port("not-a-port")


def test_candidate_ports_preserves_requested_port_first(cfg):
    """命令行覆盖端口必须优先于配置文件候选端口。"""

    cfg.server.candidate_ports = (18080, 18088)
    assert _candidate_ports(cfg, 19090) == [19090, 18080, 18088]


def test_candidate_ports_rejects_boolean_or_invalid_internal_values(cfg):
    """即使内部直接调用，也不接受 bool、0 或超范围端口。"""

    # 遍历非法端口样例
    for value in (True, False, 0, 65536, -1):
        with pytest.raises(ValueError):
            _candidate_ports(cfg, value)
