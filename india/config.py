"""Load the Indian module config and refuse any live-trading setting."""

import json
import os

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(PACKAGE_DIR, "config.json")
DEFAULT_STATE_DIR = os.path.join(PACKAGE_DIR, "state")


class LiveTradingDisabled(RuntimeError):
    """Raised when a setting would allow a real broker order."""


class ConfigError(ValueError):
    pass


def enforce_paper(cfg):
    """Paper mode is mandatory. Leverage, shorts, and live trading are not."""
    if not isinstance(cfg, dict):
        raise ConfigError("config must be a JSON object")
    if cfg.get("paper") is not True:
        raise LiveTradingDisabled(
            "Indian module refuses to run unless paper is true. "
            "No broker order was sent."
        )
    if cfg.get("live_trading") is not False:
        raise LiveTradingDisabled(
            "Indian module refuses to run unless live_trading is false. "
            "No broker order was sent."
        )
    if cfg.get("allow_fno") is True:
        raise ConfigError("F&O is not implemented in this module.")
    risk = cfg.get("risk") or {}
    if risk.get("allow_short") is True:
        raise LiveTradingDisabled("Short selling is disabled. No order was sent.")
    if risk.get("allow_leverage") is True or risk.get("allow_margin") is True:
        raise LiveTradingDisabled("Leverage is disabled. No order was sent.")
    if str(cfg.get("currency", "INR")).upper() != "INR":
        raise ConfigError("This module sizes positions in INR only.")
    return cfg


def load_config(path=None):
    path = path or DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    return enforce_paper(cfg)


def state_dir(cfg=None):
    cfg = cfg or {}
    return cfg.get("state_dir") or DEFAULT_STATE_DIR
