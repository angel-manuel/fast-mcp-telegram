"""Hosted (multi-tenant gateway) mode.

Everything specific to running one process for many tenants behind a shared
``X-Gateway-Key`` lives in this package, so the fork's changes to upstream
files stay a handful of hook calls. See ``FORK.md`` for the contract.
"""

from src.hosted.settings import HostedSettings, hosted_enabled, hosted_settings

__all__ = ["HostedSettings", "hosted_enabled", "hosted_settings"]
