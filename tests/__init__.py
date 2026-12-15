"""Offline tests. The SDK validates credentials even when Runner.run is mocked."""
import os

os.environ.setdefault("DEEPSEEK_API_KEY", "offline-test-placeholder")
os.environ.setdefault("MODEL_NAME", "offline-test")
os.environ.setdefault("AMAP_KEY", "")
