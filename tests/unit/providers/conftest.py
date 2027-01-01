from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _reset_rejected_sampling() -> Iterator[None]:
    from monkeybot.providers._openai_compat import reset_openai_compat_token_estimate_correction
    from monkeybot.providers.rejected_sampling import clear_rejected_sampling

    clear_rejected_sampling()
    reset_openai_compat_token_estimate_correction()
    yield
    clear_rejected_sampling()
    reset_openai_compat_token_estimate_correction()
