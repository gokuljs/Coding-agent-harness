"""Read the checkout's settings without changing the process environment."""

import os

from dotenv import dotenv_values


def load_settings() -> dict[str, str]:
    file_settings = {
        name: value
        for name, value in dotenv_values(".env", interpolate=False).items()
        if value is not None
    }
    return {**file_settings, **os.environ}
