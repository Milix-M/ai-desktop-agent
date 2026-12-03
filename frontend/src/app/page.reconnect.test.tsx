import { current, ws, deferred } from "@/test/workspace";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import Home from "./page";
import { controlTask, createTask, getCurrentTask, getTaskDetail, getVms } from "@/lib/api";

import type { TaskStatus, VmInfo, WsMessage } from "@/lib/types";

test("a restarted backend can restore lower task orders and release old manual input", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "state", server_id: "before", session_id: "running", session_order: 50,
    vm_id: "desktop", state: "awaiting_user", revision: 9, action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "old-consent", reason: "再起動前の入力待ち" } }));
  expect(await screen.findByText("再起動前の入力待ち")).toBeVisible();
  act(() => ws.handler?.({ type: "snapshot", server_id: "after", through_session_order: 1, tasks: [{
    server_id: "after", session_id: "restored", session_order: 1, vm_id: "desktop", state: "completed",
    is_running: false, action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0,
  }] }));
  await waitFor(() => expect(screen.queryByText("再起動前の入力待ち")).not.toBeInTheDocument());
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
});

test("a new backend's event before its snapshot can restore a lower-order live task", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "state", server_id: "before", session_id: "running", session_order: 50,
    vm_id: "desktop", state: "executing", action_count: 0, subtask_index: 0, subtask_count: 0 }));
  act(() => ws.handler?.({ type: "state", server_id: "after", session_id: "restored", session_order: 1,
    vm_id: "desktop", state: "awaiting_user", action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "new-consent", reason: "再起動後の入力待ち" } }));
  expect(await screen.findByText("再起動後の入力待ち")).toBeVisible();
  act(() => ws.handler?.({ type: "snapshot", server_id: "after", through_session_order: 0, tasks: [] }));
  expect(screen.getByText("再起動後の入力待ち")).toBeVisible();
});

test("retired backend events and snapshots cannot undo current state", async () => {
  current.running = false;
  render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  act(() => ws.handler?.({ type: "snapshot", server_id: "before", tasks: [] }));
  act(() => ws.handler?.({ type: "state", server_id: "after", session_id: "new", session_order: 1,
    vm_id: "desktop", state: "awaiting_user", action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "current", reason: "現在の入力待ち" } }));
  await screen.findByText("現在の入力待ち");
  act(() => {
    ws.handler?.({ type: "complete", server_id: "before", session_id: "obsolete", session_order: 999,
      vm_id: "desktop", revision: 99, success: true });
    ws.handler?.({ type: "action", server_id: "before", session_id: "obsolete", session_order: 999,
      vm_id: "desktop", action_type: "wait", description: "obsolete action", success: true });
    ws.handler?.({ type: "error", server_id: "before", session_id: "obsolete", session_order: 999,
      vm_id: "desktop", message: "obsolete error" });
    ws.handler?.({ type: "snapshot", server_id: "before", through_session_order: 999, tasks: [] });
    ws.handler?.({ type: "complete", session_id: "unversioned", session_order: 999,
      vm_id: "desktop", revision: 99, success: true });
  });
  expect(screen.getByText("現在の入力待ち")).toBeVisible();
  expect(screen.queryByText(/obsolete/)).not.toBeInTheDocument();
});

test("a server restart preserves the chosen environment and an unsent instruction", async () => {
  current.running = false;
  const vms = ["desktop", "second"].map(id => ({ id, name: id, status: "running", kind: "container" } as VmInfo));
  vi.mocked(getVms).mockResolvedValueOnce(vms).mockResolvedValueOnce(vms).mockResolvedValueOnce(vms);
  render(<Home />);
  fireEvent.click(await screen.findByRole("button", { name: /second.*起動中/ }));
  fireEvent.change(screen.getByRole("textbox", { name: "指示" }), { target: { value: "売上を集計してください" } });
  act(() => ws.handler?.({ type: "snapshot", server_id: "before", tasks: [] }));
  act(() => ws.handler?.({ type: "snapshot", server_id: "after", through_session_order: 0, tasks: [] }));
  await waitFor(() => expect(getVms).toHaveBeenCalledTimes(3));
  expect(screen.getByRole("button", { name: /second.*起動中/ }).closest(".vm-tab")).toHaveClass("selected");
  expect(screen.getByRole("textbox", { name: "指示" })).toHaveValue("売上を集計してください");
});

test("reconnecting to the same backend keeps the task-order fence", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "state", server_id: "same", session_id: "running", session_order: 50,
    vm_id: "desktop", state: "awaiting_user", action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "current", reason: "現在の入力待ち" } }));
  act(() => ws.handler?.({ type: "snapshot", server_id: "same", through_session_order: 1, tasks: [] }));
  expect(screen.getByText("現在の入力待ち")).toBeVisible();
  expect(screen.getByRole("button", { name: "画面を送信して再開" })).toBeEnabled();
});

test.each(["success", "failure"])("an abandoned workspace ignores a late initial status %s", async outcome => {
  const response = deferred<TaskStatus>();
  vi.mocked(getCurrentTask).mockReturnValueOnce(response.promise);
  const { unmount } = render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  unmount();
  const calls = vi.mocked(getVms).mock.calls.length;
  await act(async () => {
    if (outcome === "failure") response.reject(new Error("状態を取得できません"));
    else response.resolve({ server_id: "late", session_id: null, state: "idle", is_running: false,
      action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0 });
  });
  expect(getVms).toHaveBeenCalledTimes(calls);
});

test("reconnect snapshot releases controls after a task finishes offline", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "running", vm_id: "desktop", state: "completed", is_running: false,
    action_count: 1, success_count: 1, failure_count: 0, subtasks: [], current_subtask_index: 0,
  }] }));
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeDisabled());
  expect(screen.getByRole("textbox")).toBeEnabled();
});

test("delayed state updates cannot undo a newer completion", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "complete", session_id: "running", vm_id: "desktop", success: true, revision: 8 }));
  act(() => ws.handler?.({
    type: "state", session_id: "running", vm_id: "desktop", state: "executing", revision: 4,
    subtask_index: 0, subtask_count: 1, action_count: 1,
  }));
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeDisabled());
  expect(screen.getByRole("textbox")).toBeEnabled();
});

test("a previous task cannot complete the task now running on the same VM", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({
    type: "state", session_id: "new-task", vm_id: "desktop", state: "executing", revision: 3,
    session_order: 2, subtask_index: 0, subtask_count: 1, action_count: 0,
  } as WsMessage));
  act(() => ws.handler?.({
    type: "complete", session_id: "running", vm_id: "desktop", success: true,
    session_order: 1, revision: 20,
  } as WsMessage));
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  expect(screen.getByRole("textbox")).toBeDisabled();
  expect(screen.queryByText("タスク完了")).not.toBeInTheDocument();
});

test("an empty reconnect snapshot clears a task deleted while disconnected", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", tasks: [] }));
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox")).toBeEnabled();
});

test("reconnect releases a deleted running task even when older history remains", async () => {
  vi.mocked(getCurrentTask).mockResolvedValueOnce({
    session_id: "removed", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  });
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", through_session_order: 2, tasks: [{
    session_id: "old", vm_id: "desktop", state: "completed", is_running: false,
    session_order: 1, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  }] }));
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox")).toBeEnabled();
});

test.each(["executing", "completed"])("reconnect replaces a deleted %s task with surviving history", async state => {
  vi.mocked(getCurrentTask).mockResolvedValueOnce({
    session_id: "removed", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  });
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  if (state === "completed") act(() => ws.handler?.({
    type: "complete", session_id: "removed", vm_id: "desktop", session_order: 2, success: true,
  }));
  act(() => ws.handler?.({ type: "snapshot", through_session_order: 2, tasks: [{
    session_id: "old", vm_id: "desktop", state: "completed", is_running: false,
    session_order: 1, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [{ id: "remaining", description: "削除後に残っている作業" }], current_subtask_index: 0,
  }] }));
  expect(screen.getByText("削除後に残っている作業")).toBeVisible();
  expect(document.getElementById("state-badge")).toHaveTextContent("COMPLETED");
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  // The displayed older task must not lower the fence against deleted-task events.
  act(() => ws.handler?.({ type: "state", session_id: "removed", vm_id: "desktop", session_order: 2,
    revision: 99, state: "executing", action_count: 0, subtask_index: 0, subtask_count: 0 }));
  act(() => ws.handler?.({ type: "snapshot", through_session_order: 2, tasks: [{
    session_id: "removed", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  }] }));
  expect(screen.getByText("削除後に残っている作業")).toBeVisible();
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  act(() => ws.handler?.({ type: "state", session_id: "new", vm_id: "desktop", session_order: 3,
    state: "executing", action_count: 0, subtask_index: 0, subtask_count: 0 }));
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  expect(controlTask).toHaveBeenCalledWith("stop", "desktop", "new", undefined);
});

test("a snapshot started before a completed task cannot replace it with older history", async () => {
  vi.mocked(getCurrentTask).mockResolvedValueOnce({
    session_id: "new", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  });
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "complete", session_id: "new", vm_id: "desktop", session_order: 2, success: true }));
  act(() => ws.handler?.({ type: "snapshot", through_session_order: 1, tasks: [{
    session_id: "old", vm_id: "desktop", state: "failed", is_running: false,
    session_order: 1, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [{ id: "stale", description: "古い同期結果" }], current_subtask_index: 0,
  }] }));
  expect(document.getElementById("state-badge")).toHaveTextContent("COMPLETED");
  expect(screen.queryByText("古い同期結果")).not.toBeInTheDocument();
});

test("a snapshot started before a new task cannot clear that task", async () => {
  vi.mocked(getCurrentTask).mockResolvedValueOnce({
    session_id: "new", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  });
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", through_session_order: 1, tasks: [] }));
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  expect(screen.getByRole("textbox")).toBeDisabled();
});

test("persisted active state with no running worker does not lock the controls", async () => {
  vi.mocked(getCurrentTask).mockResolvedValueOnce({
    session_id: "running", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 1, revision: 8, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  });
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", through_session_order: 1, tasks: [{
    session_id: "running", vm_id: "desktop", state: "executing", is_running: false,
    session_order: 1, revision: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  }] }));
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox")).toBeEnabled();
  act(() => ws.handler?.({ type: "state", session_id: "running", vm_id: "desktop",
    session_order: 1, revision: 9, state: "executing", action_count: 0,
    subtask_index: 0, subtask_count: 0 }));
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
});

test("late initial restoration cannot replace a live WebSocket task with history", async () => {
  let restore!: (value: TaskStatus) => void;
  vi.mocked(getCurrentTask).mockReturnValueOnce(new Promise((resolve) => { restore = resolve; }));
  render(<Home />);
  await screen.findByRole("textbox");
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "new-task", vm_id: "desktop", state: "executing", is_running: true,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0,
  }] }));
  await act(async () => restore({
    session_id: "old", vm_id: "desktop", state: "completed", is_running: false,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0,
  }));
  expect(screen.queryByText("COMPLETED")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  expect(screen.getByRole("textbox")).toBeDisabled();
});

test("the first snapshot restores completed history when the initial HTTP request is slow", async () => {
  vi.mocked(getCurrentTask).mockReturnValueOnce(new Promise(() => {}));
  render(<Home />);
  await screen.findByRole("textbox");
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "old", vm_id: "desktop", state: "completed", is_running: false,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  }] }));
  expect(await screen.findByText("タスク: old completed task（完了）")).toBeVisible();
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
});

test("an older first snapshot cannot open history over a newer HTTP task", async () => {
  vi.mocked(getCurrentTask).mockResolvedValueOnce({
    session_id: "new", vm_id: "desktop", state: "executing", is_running: true,
    session_order: 2, revision: 3, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  });
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "old", vm_id: "desktop", state: "completed", is_running: false,
    session_order: 1, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  }] }));
  expect(getTaskDetail).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
});

test("the first snapshot selects the latest task's environment before any user navigation", async () => {
  vi.mocked(getVms).mockResolvedValueOnce([
    { id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo,
    { id: "second", name: "second", status: "running", kind: "container" } as VmInfo,
  ]);
  render(<Home />);
  const second = await screen.findByRole("button", { name: /second.*起動中/ });
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "new", vm_id: "second", state: "executing", is_running: true,
    session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
  }] }));
  expect(second.closest(".vm-tab")).toHaveClass("selected");
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
});

test.each([true, false])("live action and completion messages preserve success=%s in the visible log", async success => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => {
    ws.handler?.({ type: "action", session_id: "running", vm_id: "desktop",
      action_type: "left_click", description: success ? "保存した" : "", success });
    ws.handler?.({ type: "error", session_id: "running", vm_id: "desktop", message: "接続を確認してください" });
    ws.handler?.({ type: "complete", session_id: "running", vm_id: "desktop", success });
  });
  expect(screen.getByText(success ? "left_click 保存した" : "left_click").closest(".entry")).toHaveClass(success ? "action" : "error");
  expect(screen.getByText("接続を確認してください").closest(".entry")).toHaveClass("error");
  expect(screen.getByText(success ? "タスク完了" : "タスク失敗").closest(".entry")).toHaveClass(success ? "complete" : "error");
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
});

test("an initial response from an unseen retired backend cannot replace a newer snapshot", async () => {
  const initial = deferred<TaskStatus>();
  vi.mocked(getCurrentTask).mockReturnValueOnce(initial.promise);
  render(<Home />);
  await waitFor(() => expect(getCurrentTask).toHaveBeenCalledOnce());
  act(() => ws.handler?.({ type: "snapshot", server_id: "current-server", tasks: [{
    session_id: "current-task", vm_id: "desktop", state: "executing", is_running: true,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0,
  }] }));
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  const details = vi.mocked(getTaskDetail).mock.calls.length;
  await act(async () => initial.resolve({ server_id: "retired-server", session_id: "old", vm_id: "desktop",
    state: "completed", is_running: false, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0 }));
  expect(getTaskDetail).toHaveBeenCalledTimes(details);
  expect(screen.queryByText(/タスク: old completed task/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  await waitFor(() => expect(controlTask).toHaveBeenCalledExactlyOnceWith("stop", "desktop", "current-task", undefined));
});

test("an unbound legacy snapshot task cannot replace the selected environment's task", async () => {
  current.running = false;
  render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "legacy-unbound", vm_id: null, state: "executing", is_running: true,
    action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [{ id: "legacy", description: "環境不明の旧タスク" }], current_subtask_index: 0,
  }, {
    session_id: "bound-task", vm_id: "desktop", state: "executing", is_running: true,
    action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [{ id: "bound", description: "選択した環境のタスク" }], current_subtask_index: 0,
  }] }));
  expect(screen.getByText("選択した環境のタスク")).toBeVisible();
  expect(screen.queryByText("環境不明の旧タスク")).not.toBeInTheDocument();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  await waitFor(() => expect(controlTask).toHaveBeenCalledExactlyOnceWith("stop", "desktop", "bound-task", undefined));
});

test("a legacy snapshot before a replay acknowledgement reconciles a worker that already stopped", async () => {
  current.running = false;
  const acknowledgement = deferred<TaskStatus>();
  vi.mocked(createTask).mockReturnValueOnce(acknowledgement.promise);
  render(<Home />);
  const input = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(input).toBeEnabled());
  fireEvent.change(input, { target: { value: "報告を保存する" } });
  fireEvent.click(screen.getByRole("button", { name: "実行" }));
  await waitFor(() => expect(createTask).toHaveBeenCalledOnce());
  const accepted: TaskStatus = { session_id: "accepted", vm_id: "desktop", state: "executing",
    is_running: true, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0 };
  act(() => ws.handler?.({ type: "snapshot", tasks: [accepted] }));
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  await act(async () => acknowledgement.resolve({ ...accepted, is_running: false, replayed: true }));
  await waitFor(() => expect(input).toHaveValue(""));
  expect(input).toBeEnabled();
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByText("受付済みのタスクを確認しました")).toBeVisible();
  expect(controlTask).not.toHaveBeenCalled();
});

test("a completed first snapshot restores history and a later initial HTTP result cannot replace it", async () => {
  const initial = deferred<TaskStatus>();
  vi.mocked(getCurrentTask).mockReturnValueOnce(initial.promise);
  render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  act(() => ws.handler?.({ type: "snapshot", server_id: "current", through_session_order: 1, tasks: [{
    session_id: "old", vm_id: "desktop", state: "completed", is_running: false, session_order: 1,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0,
  }] }));
  await screen.findByText("タスク: old completed task（完了）");
  await act(async () => initial.resolve({ session_id: null, server_id: "current", state: "idle", is_running: false,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0 }));
  expect(screen.getByText("タスク: old completed task（完了）")).toBeVisible();
  expect(screen.getByTitle("old completed task").closest(".history-item")).toHaveClass("selected");
});

test.each([false, true])("the first snapshot chooses the latest task independently of legacy record order: %s", async reverse => {
  vi.mocked(getCurrentTask).mockReturnValueOnce(new Promise(() => {}));
  const first = { id: "desktop", name: "desktop", status: "running", kind: "container", managed: false,
    health: "healthy", vnc_host: "desktop", vnc_port: 5900, ws_port: 0 };
  vi.mocked(getVms).mockResolvedValue([first, { ...first, id: "second", name: "second" }]);
  render(<Home />);
  await screen.findByText("second", { selector: ".vm-tab-name" });
  const legacy: TaskStatus = { session_id: "legacy", vm_id: "desktop", state: "completed", is_running: false,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0 };
  const latest: TaskStatus = { ...legacy, session_id: "latest", session_order: 8, vm_id: "second",
    state: "executing", is_running: true };
  act(() => ws.handler?.({ type: "snapshot", server_id: "current", through_session_order: 8,
    tasks: reverse ? [latest, legacy] : [legacy, latest] }));
  await waitFor(() => expect(screen.getByText("second", { selector: ".vm-tab-name" }).closest(".vm-tab")).toHaveClass("selected"));
  expect(getTaskDetail).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  await waitFor(() => expect(controlTask).toHaveBeenCalledExactlyOnceWith("stop", "second", "latest", undefined));
});

