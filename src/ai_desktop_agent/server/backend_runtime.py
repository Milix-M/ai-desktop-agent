"""Shared services and session registries owned by the backend process."""

import uuid
from collections.abc import Callable

from ai_desktop_agent.server.schedules import (
    Scheduler,
)
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskStore
from ai_desktop_agent.server.vm_control import (
    get_vm_controller,
)
from ai_desktop_agent.server.vm_creations import (
    CreationStore,
    VmCreationService,
)
from ai_desktop_agent.server.vm_locks import AsyncKeyedLocks
from ai_desktop_agent.server.vm_pool import VmPool
from ai_desktop_agent.server.webhook import TaskWebhook
from ai_desktop_agent.vm.base import DisplayBackend

server_id = uuid.uuid4().hex

# ── 永続化ストア（遅延初期化：テスト時は差し替え可能） ──

store: TaskStore | None = None
task_webhook: TaskWebhook | None = None


def get_store() -> TaskStore:
    """タスク永続化ストアを返す（初回利用時に初期化）。"""
    global store
    if store is None:
        store = TaskStore()
    return store


def default_create_session(display: DisplayBackend | None = None) -> TaskSession:
    return TaskSession(store=get_store(), display=display)


# アクティブなセッション（後方互換：最新の1件）
active_session: TaskSession | None = None

# 全セッション（複数VMの並列実行用）： session_id -> TaskSession
sessions: dict[str, TaskSession] = {}
# Each in-flight history scan retains the sessions and deletions it observes.
# The entries are scoped to that scan, so finished sessions are not cached forever.
snapshot_readers: dict[object, dict[str, TaskSession | None]] = {}
vm_operations = AsyncKeyedLocks()
task_submissions = AsyncKeyedLocks()
android_provisioner = None

# テスト用のセッションファクトリ。テストから差し替え可能。
create_session = default_create_session  # type: ignore[var-annotated]

# VMプール（遅延初期化：テスト時は差し替え可能）
pool: VmPool | None = None
vm_creations: VmCreationService | None = None


def get_pool() -> VmPool:
    """VMプールを返す（初回利用時に初期化）。"""
    global pool
    if pool is None:
        pool = VmPool()
    return pool


def get_vm_creations() -> VmCreationService:
    global vm_creations
    if vm_creations is None:
        import os
        from pathlib import Path

        directory = Path(os.environ.get("DATA_DIR", "./data")) / "vm-creations"
        vm_creations = VmCreationService(get_pool(), CreationStore(directory))
    return vm_creations


# WebSocket コールバックのグローバルレジストリ
# セッションより長生きする WebSocket 接続のコールバックを保持し、
# 新セッション作成時に引き継ぐ。
ws_state_cbs: list[Callable] = []
ws_action_cbs: list[Callable] = []
ws_error_cbs: list[Callable] = []
ws_complete_cbs: list[Callable] = []
ws_deleted_cbs: set[Callable[[str], None]] = set()

vm_controller = get_vm_controller

scheduler: Scheduler | None = None
