from __future__ import annotations

from monkeybot.core.hooks import HookEvent, HookManager, HookPayload


class ReadLedgerCompactionHook:
    def register(self, manager: HookManager) -> None:
        manager.register(HookEvent.HISTORY_COMPACTED, self.on_history_compacted)

    async def on_history_compacted(self, payload: HookPayload) -> None:
        ledger = payload.ctx.read_ledger
        if ledger is not None:
            ledger.clear()
