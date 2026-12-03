import { current, ws, deferred } from "@/test/workspace";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import Home from "./page";
import { ApiError, controlTask, createTask, getCurrentTask, getTaskDetail, getTaskHistory, getVms } from "@/lib/api";

import type { TaskStatus } from "@/lib/types";

test("a delayed response from a retired backend cannot replace new live state or clear the draft", async () => {
  current.running = false;
  const response = deferred<TaskStatus>();
  vi.mocked(createTask).mockReturnValueOnce(response.promise);
  render(<Home />);
  const input = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(input).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", server_id: "before", through_session_order: 50, tasks: [] }));
  fireEvent.change(input, { target: { value: "報告書を保存する" } });
  fireEvent.click(screen.getByRole("button", { name: "実行" }));
  await waitFor(() => expect(createTask).toHaveBeenCalledOnce());
  act(() => ws.handler?.({ type: "state", server_id: "after", session_id: "restored", session_order: 1,
    vm_id: "desktop", state: "awaiting_user", action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "new-consent", reason: "新しいサーバーの入力待ち" } }));
  await act(async () => response.resolve({ server_id: "before", session_id: "late", session_order: 999,
    vm_id: "desktop", state: "awaiting_user", is_running: true, action_count: 0, success_count: 0,
    failure_count: 0, subtasks: [], current_subtask_index: 0,
    manual_input: { id: "old-consent", reason: "古い応答" } }));
  expect(screen.getByText("新しいサーバーの入力待ち")).toBeVisible();
  expect(input).toHaveValue("報告書を保存する");
  expect(screen.queryByText("古い応答")).not.toBeInTheDocument();
});

test("a delayed control refresh cannot introduce an old backend that was never observed", async () => {
  const response = deferred<TaskStatus>();
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  vi.mocked(getCurrentTask).mockReturnValueOnce(response.promise);
  vi.mocked(controlTask).mockRejectedValueOnce(new ApiError(409, "対象が変わりました"));
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  await waitFor(() => expect(getCurrentTask).toHaveBeenCalledWith("desktop"));
  act(() => ws.handler?.({ type: "state", server_id: "new-backend", session_id: "restored", session_order: 1,
    vm_id: "desktop", state: "awaiting_user", action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "new-consent", reason: "新しいサーバーの入力待ち" } }));
  await act(async () => response.resolve({ server_id: "old-unseen-backend", session_id: "late", session_order: 999,
    vm_id: "desktop", state: "completed", is_running: false, action_count: 0, success_count: 0,
    failure_count: 0, subtasks: [], current_subtask_index: 0 }));
  expect(screen.getByText("新しいサーバーの入力待ち")).toBeVisible();
  expect(screen.getByRole("button", { name: "画面を送信して再開" })).toBeDisabled();
});

test("a submission response can detect a restart before the WebSocket reconnects", async () => {
  current.running = false;
  vi.mocked(createTask).mockResolvedValueOnce({ server_id: "after", session_id: "new", session_order: 1,
    vm_id: "desktop", state: "executing", is_running: true, action_count: 0, success_count: 0,
    failure_count: 0, subtasks: [], current_subtask_index: 0 });
  render(<Home />);
  const input = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(input).toBeEnabled());
  act(() => ws.handler?.({ type: "state", server_id: "before", session_id: "old", session_order: 50,
    vm_id: "desktop", state: "completed", action_count: 0, subtask_index: 0, subtask_count: 0 }));
  fireEvent.change(input, { target: { value: "報告書を保存する" } });
  fireEvent.click(screen.getByRole("button", { name: "実行" }));
  await waitFor(() => expect(input).toHaveValue(""));
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
});

test("an old backend's 410 cannot force a new retry key after a restart", async () => {
  current.running = false;
  let reject!: (error: Error) => void;
  vi.mocked(createTask).mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }))
    .mockRejectedValueOnce(new ApiError(410, "新しい接続先でも受付済み"));
  render(<Home />);
  const input = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(input).toBeEnabled());
  act(() => ws.handler?.({ type: "snapshot", server_id: "before", tasks: [] }));
  fireEvent.change(input, { target: { value: "報告書を保存する" } });
  fireEvent.click(screen.getByRole("button", { name: "実行" }));
  await waitFor(() => expect(createTask).toHaveBeenCalledOnce());
  act(() => ws.handler?.({ type: "snapshot", server_id: "after", through_session_order: 0, tasks: [] }));
  await act(async () => reject(new ApiError(410, "古い接続先では削除済み")));
  fireEvent.click(await screen.findByRole("button", { name: "再送" }));
  await screen.findByRole("button", { name: "新しいタスクとして実行" });
  expect(vi.mocked(createTask).mock.calls[1][3]).toBe(vi.mocked(createTask).mock.calls[0][3]);
});

test("an abandoned submission cannot start fresh requests from a new backend response", async () => {
  current.running = false;
  const response = deferred<TaskStatus>();
  vi.mocked(createTask).mockReturnValueOnce(response.promise);
  const { unmount } = render(<Home />);
  const input = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(input).toBeEnabled());
  fireEvent.change(input, { target: { value: "報告書を保存する" } });
  fireEvent.click(screen.getByRole("button", { name: "実行" }));
  await waitFor(() => expect(createTask).toHaveBeenCalledOnce());
  unmount();
  const calls = [getVms, getTaskHistory, getTaskDetail].map(fn => vi.mocked(fn).mock.calls.length);
  await act(async () => response.resolve({ server_id: "late", session_id: "task", vm_id: "desktop", state: "executing", is_running: true,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0 }));
  expect([getVms, getTaskHistory, getTaskDetail].map(fn => vi.mocked(fn).mock.calls.length)).toEqual(calls);
  expect(createTask).toHaveBeenCalledOnce();
  expect(screen.queryByRole("textbox", { name: "指示" })).not.toBeInTheDocument();
});

test("controls carry the identity of the live task even while viewing history", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText("タスク: old completed task（完了）");
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  expect(controlTask).toHaveBeenCalledWith("stop", "desktop", "running", undefined);
});

test("a stale control refreshes the live task without retrying the operation", async () => {
  const latest = { session_id: "replacement", vm_id: "desktop", state: "awaiting_user", is_running: true,
    revision: 2, session_order: 2, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0,
    manual_input: { id: "replacement-consent", reason: "新しいタスクの入力を待っています" } };
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  vi.mocked(getCurrentTask).mockResolvedValueOnce(latest);
  vi.mocked(controlTask).mockRejectedValueOnce(new ApiError(409, "操作対象のタスクが切り替わりました"));
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  expect(await screen.findByText("新しいタスクの入力を待っています")).toBeVisible();
  expect(controlTask).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "画面を送信して再開" })).toBeDisabled();
});

test("a live state without a task identity cannot send a control", async () => {
  current.running = false;
  render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  act(() => ws.handler?.({ type: "state", vm_id: "desktop", state: "executing",
    action_count: 0, subtask_index: 0, subtask_count: 0 }));
  await screen.findByText("EXECUTING");
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  expect(controlTask).not.toHaveBeenCalled();
});

test("a control conflict releases controls when the task disappeared", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  act(() => ws.handler?.({ type: "state", session_id: "running", session_order: 1,
    vm_id: "desktop", state: "executing", action_count: 0, subtask_index: 0, subtask_count: 0 }));
  vi.mocked(getCurrentTask).mockResolvedValueOnce({ session_id: null, vm_id: "desktop", state: "idle",
    is_running: false, session_order: 0, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0 });
  vi.mocked(controlTask).mockRejectedValueOnce(new ApiError(409, "タスクがありません"));
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeDisabled());
  expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
});

test.each([null, "running"])("a late control refresh for %s preserves a newer live task", async (id) => {
  const refresh = deferred<TaskStatus>();
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  vi.mocked(getCurrentTask).mockReturnValueOnce(refresh.promise);
  vi.mocked(controlTask).mockRejectedValueOnce(new ApiError(409, "操作対象のタスクが切り替わりました"));
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  await waitFor(() => expect(getCurrentTask).toHaveBeenCalledWith("desktop"));
  act(() => ws.handler?.({ type: "state", session_id: "replacement", session_order: 2,
    vm_id: "desktop", state: "awaiting_user", revision: 9, action_count: 0, subtask_index: 0, subtask_count: 0,
    manual_input: { id: "replacement-consent", reason: "新しいタスクの入力待ち" } }));
  await act(async () => refresh.resolve({ session_id: id, session_order: id ? 1 : 0,
    vm_id: "desktop", state: id ? "completed" : "idle", is_running: false,
    action_count: 0, success_count: 0, failure_count: 0, subtasks: [], current_subtask_index: 0 }));
  expect(screen.getByText("新しいタスクの入力待ち")).toBeVisible();
  expect(screen.getByRole("button", { name: "画面を送信して再開" })).toBeDisabled();
  expect(controlTask).toHaveBeenCalledTimes(1);
});

test("manual input survives reconnect and sends consent for only the current request", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  expect(screen.getByTestId("desktop-viewer")).toHaveAttribute("data-input-enabled", "false");
  act(() => ws.handler?.({ type: "snapshot", tasks: [{
    session_id: "running", vm_id: "desktop", state: "awaiting_user", is_running: true,
    action_count: 1, success_count: 1, failure_count: 0, subtasks: [], current_subtask_index: 0,
    manual_input: { id: "current-request", reason: "ログイン情報を入力してください" },
  }] }));
  expect(await screen.findByText("ログイン情報を入力してください")).toBeVisible();
  expect(screen.getByTestId("desktop-viewer")).toHaveAttribute("data-input-enabled", "true");
  expect(screen.getByRole("textbox")).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "画面を送信して再開" }));
  expect(controlTask).toHaveBeenCalledWith("resume", "desktop", "running", "current-request");
  act(() => ws.handler?.({ type: "state", session_id: "running", vm_id: "desktop", state: "executing", revision: 9,
    action_count: 2, subtask_index: 0, subtask_count: 1, manual_input: null }));
  await waitFor(() => expect(screen.queryByText("ログイン情報を入力してください")).not.toBeInTheDocument());
  expect(screen.getByTestId("desktop-viewer")).toHaveAttribute("data-input-enabled", "false");
  expect(screen.getByRole("button", { name: "再開" })).toBeDisabled();
});

test("reauthentication preserves an unsent instruction while explicit logout clears it", async () => {
  current.running = false;
  render(<Home />);
  const instruction = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(instruction).toBeEnabled());
  fireEvent.change(instruction, { target: { value: "売上報告を作成して保存する" } });
  act(() => window.dispatchEvent(new Event("auth-required")));
  fireEvent.change(await screen.findByLabelText("接続キー"), { target: { value: "operator-key" } });
  fireEvent.click(screen.getByRole("button", { name: "ログイン" }));
  expect(await screen.findByRole("textbox", { name: "指示" })).toHaveValue("売上報告を作成して保存する");
  fireEvent.click(screen.getByRole("button", { name: "ログアウト" }));
  fireEvent.change(await screen.findByLabelText("接続キー"), { target: { value: "operator-key" } });
  fireEvent.click(screen.getByRole("button", { name: "ログイン" }));
  expect(await screen.findByRole("textbox", { name: "指示" })).toHaveValue("");
});

test("a replay restores the manual request but waits for synchronization before screen sharing", async () => {
  current.running = false;
  const accepted: TaskStatus = {
    session_id: "accepted", session_order: 2, revision: 8, vm_id: "desktop",
    state: "awaiting_user", is_running: true, replayed: true,
    action_count: 1, success_count: 1, failure_count: 0, current_subtask_index: 0, subtasks: [],
    manual_input: { id: "consent-id", reason: "ログインしてください" },
  };
  vi.mocked(createTask).mockRejectedValueOnce(new Error("response lost")).mockResolvedValueOnce(accepted);
  render(<Home />);
  const input = await screen.findByRole("textbox", { name: "指示" });
  await waitFor(() => expect(input).toBeEnabled());
  fireEvent.change(input, { target: { value: "報告書を保存する" } });
  fireEvent.click(screen.getByRole("button", { name: "実行" }));
  fireEvent.click(await screen.findByRole("button", { name: "再送" }));
  expect(await screen.findByText("ログインしてください")).toBeVisible();
  expect(screen.getByText("受付済みのタスクを確認しました")).toBeVisible();
  expect(createTask).toHaveBeenNthCalledWith(2, "報告書を保存する", "desktop", false, vi.mocked(createTask).mock.calls[0][3]);
  expect(screen.getByRole("button", { name: "画面を送信して再開" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "画面を送信して再開" }));
  expect(controlTask).not.toHaveBeenCalled();
  act(() => ws.handler?.({ type: "snapshot", tasks: [accepted] }));
  fireEvent.click(screen.getByRole("button", { name: "画面を送信して再開" }));
  expect(controlTask).toHaveBeenCalledWith("resume", "desktop", "accepted", "consent-id");
});

test("a failed control refresh is visible without pretending that the task has stopped", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  vi.mocked(controlTask).mockRejectedValueOnce(new ApiError(409, "タスクが切り替わりました"));
  vi.mocked(getCurrentTask).mockRejectedValueOnce(new Error("offline"));
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  expect(await screen.findByText("最新の状態を取得できません")).toBeVisible();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeDisabled();
  expect(controlTask).toHaveBeenCalledExactlyOnceWith("stop", "desktop", "running", undefined);
});

