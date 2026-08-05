"""설정 로딩 검증."""

from __future__ import annotations

import json

import pytest

from surge.config import SurgeConfig, load_config


def test_defaults_match_the_stated_objective():
    config = load_config({})
    assert config.target_gain == pytest.approx(0.30)
    assert config.horizon_days == 21
    assert config.markets == ("KOSPI", "KOSDAQ")
    # 우선순위는 기본적 분석이 주도한다.
    assert config.weight_fundamental > config.weight_technical
    assert config.weight_fundamental + config.weight_technical == pytest.approx(1.0)


def test_environment_variables_override_defaults(monkeypatch):
    monkeypatch.setenv("SURGE_TOP_N", "12")
    monkeypatch.setenv("SURGE_TARGET_GAIN", "0.25")
    monkeypatch.setenv("SURGE_MARKETS", "KOSPI")
    monkeypatch.setenv("SURGE_EXCLUDE_PREFERRED", "false")

    config = load_config({})
    assert config.top_n == 12
    assert config.target_gain == pytest.approx(0.25)
    assert config.markets == ("KOSPI",)
    assert config.exclude_preferred is False


def test_config_file_is_read_and_overridden_by_arguments(monkeypatch, tmp_path):
    path = tmp_path / "surge.json"
    path.write_text(json.dumps({"top_n": 3, "stop_loss": 0.09}), encoding="utf-8")
    monkeypatch.setenv("SURGE_CONFIG_FILE", str(path))

    config = load_config({"top_n": 5})
    assert config.top_n == 5  # 인자가 파일보다 우선
    assert config.stop_loss == pytest.approx(0.09)


def test_unknown_keys_are_ignored():
    config = load_config({"nonexistent_option": 1, "top_n": 4})
    assert config.top_n == 4
    assert isinstance(config, SurgeConfig)


def test_to_dict_is_json_serialisable():
    payload = load_config({}).to_dict()
    assert json.loads(json.dumps(payload))["markets"] == ["KOSPI", "KOSDAQ"]
