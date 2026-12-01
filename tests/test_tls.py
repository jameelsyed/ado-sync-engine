import ssl

import pytest
import requests.adapters as adapters
import urllib3.util.ssl_ as u3_ssl

from adosync import tls
from adosync.errors import ConfigError
from adosync.secrets import EnvSecretProvider


def test_truthy_values():
    assert tls.truthy("1") and tls.truthy("Yes") and tls.truthy(" true ")
    assert not tls.truthy("") and not tls.truthy("0") and not tls.truthy(None)


def test_relax_strict_clears_only_the_strict_flag(monkeypatch):
    strict = ssl.VERIFY_X509_STRICT
    original = u3_ssl.create_urllib3_context
    original_adapter_ctx = getattr(adapters, "_preloaded_ssl_context", None)
    original_adapter_fn = getattr(adapters, "create_urllib3_context", None)
    import urllib3.connection as u3_conn
    import urllib3.util as u3_util
    saved = {"util": getattr(u3_util, "create_urllib3_context", None),
             "conn": getattr(u3_conn, "create_urllib3_context", None)}

    def strict_factory(*args, **kwargs):                     # simulates Python 3.13 and later defaults
        ctx = original(*args, **kwargs)
        ctx.verify_flags |= strict
        return ctx

    monkeypatch.setattr(u3_ssl, "create_urllib3_context", strict_factory)
    if original_adapter_ctx is not None:
        original_adapter_ctx.verify_flags |= strict
    try:
        message = tls.relax_x509_strict()
        ctx = u3_ssl.create_urllib3_context()
        assert not (ctx.verify_flags & strict)
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname      # verification stays on
        if original_adapter_ctx is not None:
            assert not (adapters._preloaded_ssl_context.verify_flags & strict)
        assert "still verified" in message
    finally:
        if original_adapter_fn is not None:
            adapters.create_urllib3_context = original_adapter_fn
        if saved["util"] is not None:
            u3_util.create_urllib3_context = saved["util"]
        if saved["conn"] is not None:
            u3_conn.create_urllib3_context = saved["conn"]


def test_system_certs_without_truststore_gives_a_clear_error(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "truststore":
            raise ImportError("no truststore")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ConfigError, match="pip install truststore"):
        tls.use_system_certificates()


def test_settings_come_from_the_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ADOSYNC_SYSTEM_CERTS", raising=False)
    (tmp_path / ".env").write_text("ADOSYNC_SYSTEM_CERTS=1\n")
    provider = EnvSecretProvider(tmp_path / ".env")
    assert tls.truthy(provider.setting("ADOSYNC_SYSTEM_CERTS"))
    assert provider.setting("ADOSYNC_RELAX_X509_STRICT") == ""


def test_configure_tls_does_nothing_by_default():
    assert tls.configure_tls() == []
