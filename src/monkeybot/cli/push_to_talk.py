from __future__ import annotations

from monkeybot_cli.realtime import push_to_talk as _impl
from monkeybot_cli.realtime.push_to_talk import PushToTalkError, PushToTalkGate

_HAS_PYNPUT = _impl._HAS_PYNPUT
keyboard = _impl.keyboard

__all__ = ["PushToTalkError", "PushToTalkGate", "_HAS_PYNPUT", "keyboard"]
