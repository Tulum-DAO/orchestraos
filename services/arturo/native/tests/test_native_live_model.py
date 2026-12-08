"""The live model is gpt-live-1.1 by default (the owner asked for it by name on 2026-12-08: it listens while it speaks
and transcribes more accurately); ARTURO_NATIVE_LIVE_MODEL=gpt-live-1 is the rollback, with no code change."""
import pytest

from services.arturo.native import protocol


def test_the_default_is_gpt_live_1_1_and_the_env_rolls_back():
    assert protocol.live_model({}) == "gpt-live-1.1"
    assert protocol.live_model({protocol.MODEL_ENV: "gpt-live-1"}) == "gpt-live-1"
    assert protocol.live_model({protocol.MODEL_ENV: " gpt-live-1.1 "}) == "gpt-live-1.1"
    assert protocol.live_model({protocol.MODEL_ENV: "gpt-4o-realtime"}) == "gpt-live-1.1"   # unknown: the default


def _start(model):
    f = protocol.session_start("hi", [], "gpt-6-luna", "backend")
    f["session"]["model"] = model
    return f


def test_a_session_start_names_a_known_live_model():
    assert protocol.session_start("hi", [], "gpt-6-luna", "backend")["session"]["model"] == protocol.MODEL
    for m in protocol.LIVE_MODELS:
        protocol.validate_client(_start(m))
    with pytest.raises(ValueError):
        protocol.validate_client(_start("gpt-4o-realtime"))
