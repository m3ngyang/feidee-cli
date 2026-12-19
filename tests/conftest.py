import pytest


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """重试/轮询里的 time.sleep 在测试中不真正等待。"""
    monkeypatch.setattr("time.sleep", lambda _s: None)
