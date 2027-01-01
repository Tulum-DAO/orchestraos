"""A voice turn's prompt lists at most ARTURO_VOICE_DECISIONS_MAX pending decisions (default 10); text turns list all."""
import importlib.util
import pathlib

SRC = pathlib.Path("services/arturo/arturo-proxy.py")


def _proxy():
    spec = importlib.util.spec_from_file_location("arturo_proxy_decisions_cap", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_is_ten_and_zero_means_all(monkeypatch):
    mod = _proxy()
    monkeypatch.delenv("ARTURO_VOICE_DECISIONS_MAX", raising=False)
    assert mod._voice_decisions_max() == 10
    monkeypatch.setenv("ARTURO_VOICE_DECISIONS_MAX", "0")
    assert mod._voice_decisions_max() is None
    monkeypatch.setenv("ARTURO_VOICE_DECISIONS_MAX", "junk")
    assert mod._voice_decisions_max() == 10


def test_only_the_voice_channel_passes_the_cap():
    src = SRC.read_text()
    assert ('max_lines=_voice_decisions_max() if calling_channel == "voice"' in src.replace("\n", " ")
            or "max_lines=_voice_decisions_max() if calling_channel == \"voice\"" in src)
