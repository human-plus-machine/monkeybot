import importlib.util
import os

os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")

if (
    importlib.util.find_spec("opentelemetry") is not None
    and importlib.util.find_spec("opentelemetry.sdk") is not None
):
    pytest_plugins = ["tests.unit.observability.conftest"]
