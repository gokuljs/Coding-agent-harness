"""Read the checkout's settings without changing the process environment."""

import os
from pathlib import Path

from dotenv import dotenv_values


CHECKOUT = Path(__file__).resolve().parents[2]


def load_settings() -> dict[str, str]:
    file_settings = {
        name: value
        for name, value in dotenv_values(CHECKOUT / ".env", interpolate=False).items()
        if value is not None
    }
    return {**file_settings, **os.environ}
