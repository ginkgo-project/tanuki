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


def test_example_prices_have_both_levels():
    p = load_config(EXAMPLE).prices["claude-haiku-5-5"]
    assert (p.input, p.output, p.cache_write, p.cache_write_1h, p.cache_read) == (0.10, 0.50, 0.125, 0.20, 0.01)
    lc = p.long_context
    assert lc.above_tokens == 100_000
    assert (lc.input, lc.output, lc.cache_write, lc.cache_write_1h, lc.cache_read) == (0.50, 2.50, 0.625, 1.00, 0.05)


@pytest.mark.parametrize(
    "long_context, msg",
    [
        ({"above_tokens": 0}, "above_tokens"),
        ({"above_tokens": 1.5}, "above_tokens"),
        ({"output": 0}, "long_context"),
        ({"cache_write_1h": -1}, "long_context"),
        ({"surprise": 1}, "surprise"),
        ("not a table", "long_context"),
    ],
)
def test_invalid_long_context_rejected(long_context, msg):
    data = tomllib.loads(EXAMPLE.read_text())
    price = data["prices"]["claude-haiku-5-5"]
    price["long_context"] = (long_context if isinstance(long_context, str)
                             else {**price["long_context"], **long_context})
    with pytest.raises(ConfigError, match=msg):
        config_from_dict(data, EXAMPLE.parent)


def test_negative_one_hour_cache_price_rejected():
    data = tomllib.loads(EXAMPLE.read_text())
    data["prices"]["claude-haiku-5-5"]["cache_write_1h"] = -0.1
    with pytest.raises(ConfigError, match="prices"):
        config_from_dict(data, EXAMPLE.parent)


def test_unknown_key_rejected():
    data = tomllib.loads(EXAMPLE.read_text())
    data["review"]["concurency"] = 2
    with pytest.raises(ConfigError, match="concurency"):
        config_from_dict(data, EXAMPLE.parent)


def test_relative_state_dir_resolved_against_config_dir():
    cfg = load_config(EXAMPLE)
    assert cfg.state_dir == EXAMPLE.parent / "var"
