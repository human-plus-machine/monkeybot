from __future__ import annotations

from monkeybot_cli.realtime.session import (  # noqa: F401
    app,
    main,
    run_talk_session,
    talk,
    version,
)

__all__ = ["app", "main", "run_talk_session", "talk", "version"]


if __name__ == "__main__":
    main()
