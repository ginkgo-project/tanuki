"""Tanuki configuration, read from a TOML file."""

from __future__ import annotations

import dataclasses
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_LINK_PREFIXES = (
    "https://github.com/ginkgo-project/",
    "https://ginkgo-project.github.io/",
)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class GitHubConfig:
    app_id: int
    private_key_path: Path
    bot_login: str
    repos: tuple[str, ...]
    api_url: str = "https://api.github.com"
    poll_interval_s: int = 10
    missed_command_max_age_h: int = 24


@dataclass(frozen=True)
class AuthConfig:
    teams: tuple[str, ...] = ()
    allowlist: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewConfig:
    model: str
    budget_per_review_usd: float
    monthly_budget_usd: float
    concurrency: int = 3
    timeout_s: int = 900
    max_inline_comments: int = 30
    max_message_chars: int = 1000
    allowed_link_prefixes: tuple[str, ...] = DEFAULT_LINK_PREFIXES
    tanuki_url: str = "https://github.com/ginkgo-project/tanuki"


@dataclass(frozen=True)
class RulesConfig:
    reviewing: str = "REVIEWING.md"
    review_skill: str = ".agents/skills/ginkgo-code-review/SKILL.md"
    review_references: str = ".agents/skills/ginkgo-code-review/references"
    test_skill: str = ".agents/skills/ginkgo-test/SKILL.md"
    agents: str = "AGENTS.md"
    replace_in_src: tuple[str, ...] = (
        "AGENTS.md",
        "CLAUDE.md",
        "REVIEWING.md",
        ".agents",
        ".claude",
        ".github/copilot-instructions.md",
    )
    fallback_branch: str = "develop"


@dataclass(frozen=True)
class ContainerConfig:
    runtime: str = "podman"
    image: str = "localhost/tanuki-reviewer:latest"
    network: str = "tanuki-internal"
    cpus: float = 1.0
    memory: str = "1536m"
    pids_limit: int = 256
    proxy_url: str = "http://tanuki-proxy:8080"


@dataclass(frozen=True)
class ProxyConfig:
    admin_token_path: Path
    admin_url: str = "http://127.0.0.1:8080"
    extra_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class LongContextPrice:
    """Prices for a request whose prompt (input and cache tokens) is over above_tokens."""

    above_tokens: int
    input: float
    output: float
    cache_write: float
    cache_read: float
    cache_write_1h: float | None = None


@dataclass(frozen=True)
class Price:
    """USD per million tokens; cache_write is the 5-minute cache, cache_write_1h the 1-hour one."""

    input: float
    output: float
    cache_write: float
    cache_read: float
    cache_write_1h: float | None = None
    long_context: LongContextPrice | None = None


@dataclass(frozen=True)
class Config:
    github: GitHubConfig
    auth: AuthConfig
    review: ReviewConfig
    rules: RulesConfig
    container: ContainerConfig
    proxy: ProxyConfig
    prices: dict[str, Price]
    state_dir: Path
    log_retention_days: int = 90


_PATH_FIELDS = {"private_key_path", "admin_token_path"}


def _build(cls: type, table: str, values: Any, base_dir: Path):
    if not isinstance(values, dict):
        raise ConfigError(f"[{table}] must be a table")
    known = {f.name: f for f in dataclasses.fields(cls)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ConfigError(f"unknown key(s) in [{table}]: {', '.join(unknown)}")
    kwargs = {}
    for name, value in values.items():
        if name in _PATH_FIELDS:
            value = _path(value, base_dir)
        elif isinstance(value, list):
            value = tuple(value)
        kwargs[name] = value
    try:
        return cls(**kwargs)
    except TypeError as e:
        raise ConfigError(f"[{table}]: {e}") from None


def _path(value: Any, base_dir: Path) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else base_dir / p


def _check_price(p: Price | LongContextPrice, table: str) -> None:
    _check(p.input > 0 and p.output > 0 and p.cache_write >= 0 and p.cache_read >= 0
           and (p.cache_write_1h is None or p.cache_write_1h >= 0),
           f"{table}: input and output must be > 0, cache prices >= 0")


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def config_from_dict(data: dict, base_dir: Path) -> Config:
    """Build and validate a Config; relative paths are resolved against base_dir."""
    tables = {
        "github": GitHubConfig,
        "auth": AuthConfig,
        "review": ReviewConfig,
        "rules": RulesConfig,
        "container": ContainerConfig,
        "proxy": ProxyConfig,
    }
    top = {"state_dir", "log_retention_days", "prices"}
    unknown = sorted(set(data) - set(tables) - top)
    if unknown:
        raise ConfigError(f"unknown top-level key(s): {', '.join(unknown)}")
    for required in ("github", "review", "proxy", "state_dir"):
        _check(required in data, f"missing {required}")
    parts = {
        name: _build(cls, name, data.get(name, {}), base_dir)
        for name, cls in tables.items()
    }
    prices = {}
    for model, values in data.get("prices", {}).items():
        values = dict(values) if isinstance(values, dict) else values
        long_values = values.pop("long_context", None) if isinstance(values, dict) else None
        price = _build(Price, f"prices.{model}", values, base_dir)
        _check_price(price, f"prices.{model}")
        if long_values is not None:
            table = f"prices.{model}.long_context"
            long = _build(LongContextPrice, table, long_values, base_dir)
            _check(isinstance(long.above_tokens, int) and not isinstance(long.above_tokens, bool)
                   and long.above_tokens > 0, f"{table}: above_tokens must be a positive integer")
            _check_price(long, table)
            price = dataclasses.replace(price, long_context=long)
        prices[model] = price
    cfg = Config(
        **parts,
        prices=prices,
        state_dir=_path(data["state_dir"], base_dir),
        log_retention_days=data.get("log_retention_days", 90),
    )
    _validate(cfg)
    return cfg


def _validate(cfg: Config) -> None:
    g, r = cfg.github, cfg.review
    _check(bool(g.bot_login), "github.bot_login must not be empty")
    _check(len(g.repos) > 0, "github.repos must not be empty")
    _check(all(repo.count("/") == 1 for repo in g.repos),
           "github.repos entries must look like owner/name")
    _check(g.poll_interval_s >= 1, "github.poll_interval_s must be >= 1")
    _check(g.missed_command_max_age_h >= 1,
           "github.missed_command_max_age_h must be >= 1")
    _check(all(t.count("/") == 1 for t in cfg.auth.teams),
           "auth.teams entries must look like org/team-slug")
    _check(r.budget_per_review_usd > 0, "review.budget_per_review_usd must be > 0")
    _check(r.monthly_budget_usd > 0, "review.monthly_budget_usd must be > 0")
    _check(r.concurrency >= 1, "review.concurrency must be >= 1")
    _check(r.timeout_s >= 60, "review.timeout_s must be >= 60")
    _check(r.max_inline_comments >= 0, "review.max_inline_comments must be >= 0")
    _check(r.max_message_chars >= 1, "review.max_message_chars must be >= 1")
    _check(r.model in cfg.prices, f"no price for model {r.model!r} in [prices]")
    for model in cfg.proxy.extra_models:
        _check(model in cfg.prices, f"no price for model {model!r} in [prices]")
    _check(cfg.log_retention_days >= 1, "log_retention_days must be >= 1")


def load_config(path: Path) -> Config:
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from None
    return config_from_dict(data, path.resolve().parent)
