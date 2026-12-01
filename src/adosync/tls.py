"""Optional TLS settings for networks that inspect HTTPS traffic (common on corporate laptops).

Python 3.13 and later reject some corporate root certificates that older versions accepted
(error: "CA cert does not include key usage extension"). Two opt-in fixes, both keep
certificate and hostname verification switched on:

1. system certificates: verify against the Windows certificate store (needs: pip install truststore).
2. relax strict: turn off only the extra strict-format check (VERIFY_X509_STRICT). The chain and
   hostname are still verified.

Turn them on with --system-certs or --relax-x509-strict, or in the env file with
ADOSYNC_SYSTEM_CERTS=1 or ADOSYNC_RELAX_X509_STRICT=1.
"""
from __future__ import annotations

import ssl

from .errors import ConfigError

TRUTHY = {"1", "true", "yes", "on"}


def truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in TRUTHY


def use_system_certificates() -> str:
    try:
        import truststore
    except ImportError as exc:
        raise ConfigError("System certificates need the 'truststore' package. Run: pip install truststore") from exc
    truststore.inject_into_ssl()
    return "TLS: verifying certificates against the operating system certificate store (truststore)"


def relax_x509_strict() -> str:
    flag = getattr(ssl, "VERIFY_X509_STRICT", 0)

    def clear(context):
        try:
            context.verify_flags &= ~flag
        except (AttributeError, ValueError):
            pass
        return context

    import urllib3.util.ssl_ as u3_ssl
    original = u3_ssl.create_urllib3_context

    def patched(*args, **kwargs):
        return clear(original(*args, **kwargs))

    u3_ssl.create_urllib3_context = patched
    import importlib
    for name in ("urllib3.util", "urllib3.connection", "requests.adapters"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        if getattr(module, "create_urllib3_context", None) is not None:
            module.create_urllib3_context = patched
    try:
        import requests.adapters as adapters
        preloaded = getattr(adapters, "_preloaded_ssl_context", None)
        if preloaded is not None:
            clear(preloaded)
    except ImportError:
        pass
    return "TLS: strict certificate format check relaxed (chain and hostname are still verified)"


def configure_tls(system_certs: bool = False, relax_strict: bool = False) -> list[str]:
    """Apply the requested options before any connection is made. Returns messages to show the user."""
    messages: list[str] = []
    if system_certs:
        messages.append(use_system_certificates())
    if relax_strict:
        messages.append(relax_x509_strict())
    return messages
