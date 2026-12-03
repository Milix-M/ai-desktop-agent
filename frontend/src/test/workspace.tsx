import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";
import { getCurrentTask, getTaskDetail, getTaskHistory, getVms, login } from "@/lib/api";

import type { TaskDetail, WsMessage } from "@/lib/types";

vi.mock("@/components/VncViewer", () => ({ default: ({ allowInput = false }: { allowInput?: boolean }) =>
  <div data-testid="desktop-viewer" data-input-enabled={String(allowInput)} /> }));
vi.mock("@/components/VMControls", () => ({ default: () => null }));
export const ws = { handler: null as null | ((message: WsMessage) => void) };
export const current = { running: true };
vi.mock("@/hooks/useWebSocket", () => ({ useWebSocket: (handler: typeof ws.handler) => { ws.handler = handler; } }));
vi.mock("@/lib/api", () => ({
  ApiError: class extends Error { constructor(public readonly status: number, message: string) { super(message); } },
  getAuthStatus: async () => ({ authenticated: true }),
  login: vi.fn(), logout: vi.fn(),
  getVms: vi.fn(async () => [{ id: "desktop", name: "desktop", status: "running", kind: "container", ws_port: 6081 }]),
  getCurrentTask: vi.fn(async () => ({ session_id: current.running ? "running" : null, vm_id: "desktop", state: current.running ? "executing" : "idle", is_running: current.running, subtasks: [], current_subtask_index: 0 })),
  getTaskHistory: vi.fn(async () => [{ id: "old", vm_id: "desktop", instruction: "old completed task", state: "completed", updated_at: 0 }]),
  getTaskDetail: vi.fn(async () => ({ id: "old", vm_id: "desktop", instruction: "old completed task", state: "completed", subtasks: [], actions: [], current_subtask_index: 0, updated_at: 0 })),
  getVncWsUrl: () => "ws://localhost:6081",
  controlTask: vi.fn(), createTask: vi.fn(), deleteTask: vi.fn(),
  createVm: vi.fn(), deleteVm: vi.fn(), stopVm: vi.fn(), startVm: vi.fn(),
}));

afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  current.running = true;
  vi.mocked(login).mockResolvedValue({ authenticated: true });
  vi.mocked(getVms).mockResolvedValue([{ id: "desktop", name: "desktop", status: "running",
    kind: "container", managed: false, health: null, vnc_host: "desktop", vnc_port: 5900, ws_port: 6081 }]);
  vi.mocked(getCurrentTask).mockImplementation(async () => ({ session_id: current.running ? "running" : null,
    vm_id: "desktop", state: current.running ? "executing" : "idle", is_running: current.running,
    subtasks: [], current_subtask_index: 0, action_count: 0, success_count: 0, failure_count: 0 }));
  vi.mocked(getTaskHistory).mockResolvedValue([{ id: "old", vm_id: "desktop", instruction: "old completed task",
    state: "completed", updated_at: 0, success: true, action_count: 0, success_count: 0, failure_count: 0 }]);
  vi.mocked(getTaskDetail).mockResolvedValue({ ...detail("old"), instruction: "old completed task" });
});

export function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

export function detail(id: string): TaskDetail {
  return { id, vm_id: "desktop", instruction: id, state: "completed", success: true,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], actions: [],
    current_subtask_index: 0, updated_at: 0, created_at: 0, goal: {} };
}

