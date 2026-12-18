import tomllib
from pathlib import Path

import pytest

from tanuki.config import ConfigError, config_from_dict, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


def test_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.github.bot_login == "gko-tanuki"
    assert cfg.review.model == "claude-haiku-5-5"
    assert cfg.review.concurrency == 3 and cfg.review.timeout_s == 900
    assert cfg.rules.fallback_branch == "develop"
    assert "claude-haiku-5-5" in cfg.prices
    assert cfg.github.repos == ("ginkgo-project/tanuki-playground",)


@pytest.mark.parametrize(
    "patch, msg",
    [
        ({"review": {"budget_per_review_usd": 0}}, "budget_per_review_usd"),
        ({"review": {"monthly_budget_usd": -1}}, "monthly_budget_usd"),
        ({"review": {"concurrency": 0}}, "concurrency"),
        ({"github": {"repos": []}}, "repos"),
        ({"review": {"model": "unpriced-model"}}, "price"),
    ],
)
def test_invalid_config_rejected(patch, msg):
    data = tomllib.loads(EXAMPLE.read_text())
    for table, values in patch.items():
        data[table].update(values)
    with pytest.raises(ConfigError, match=msg):
        config_from_dict(data, EXAMPLE.parent)


def test_unknown_key_rejected():
    data = tomllib.loads(EXAMPLE.read_text())
    data["review"]["concurency"] = 2
    with pytest.raises(ConfigError, match="concurency"):
        config_from_dict(data, EXAMPLE.parent)


def test_relative_state_dir_resolved_against_config_dir():
    cfg = load_config(EXAMPLE)
    assert cfg.state_dir == EXAMPLE.parent / "var"
