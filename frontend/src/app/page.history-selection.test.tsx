import { current, ws, detail, deferred } from "@/test/workspace";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import Home from "./page";
import { ApiError, controlTask, deleteTask, getCurrentTask, getTaskDetail, getTaskHistory, getVms } from "@/lib/api";

import type { TaskDetail, TaskHistoryItem, VmInfo } from "@/lib/types";

test("the schedule management link opens the requested history while another task is active", async () => {
  window.history.replaceState({}, "", "/?task=old");
  try {
    render(<Home />);
    expect(await screen.findByText(/タスク: old completed task/)).toBeVisible();
    expect(screen.getByRole("link", { name: "予約管理" })).toHaveAttribute("href", "/schedules");
    expect(getTaskDetail).toHaveBeenCalledWith("old");
  } finally {
    window.history.replaceState({}, "", "/");
  }
});

test("a server restart reloads the selected history and ignores its old pending response", async () => {
  current.running = false;
  const slow = deferred<TaskDetail>();
  vi.mocked(getTaskDetail).mockReturnValueOnce(slow.promise).mockResolvedValueOnce({
    ...detail("restored history"), vm_id: "archived",
  });
  render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  act(() => ws.handler?.({ type: "snapshot", server_id: "before", tasks: [] }));
  fireEvent.click(await screen.findByTitle("old completed task"));
  act(() => ws.handler?.({ type: "snapshot", server_id: "after", through_session_order: 0, tasks: [] }));
  await screen.findByText("タスク: restored history（完了）");
  await act(async () => slow.resolve(detail("stale history")));
  expect(screen.getByText("タスク: restored history（完了）")).toBeVisible();
  expect(screen.queryByText("タスク: stale history（完了）")).not.toBeInTheDocument();
});

test.each(["success", "failure"])("an abandoned history deletion ignores a late %s", async outcome => {
  const removal = deferred<{ status: string }>();
  vi.mocked(deleteTask).mockReturnValueOnce(removal.promise);
  const workspace = render(<Home />);
  fireEvent.click(await screen.findByRole("button", { name: "old completed taskを削除" }));
  await waitFor(() => expect(deleteTask).toHaveBeenCalledExactlyOnceWith("old"));
  workspace.unmount();
  const calls = [getVms, getTaskHistory, getTaskDetail].map(fn => vi.mocked(fn).mock.calls.length);
  await act(async () => {
    if (outcome === "failure") removal.reject(new ApiError(503, "保存先を確認してください"));
    else removal.resolve({ status: "deleted" });
  });
  expect([getVms, getTaskHistory, getTaskDetail].map(fn => vi.mocked(fn).mock.calls.length)).toEqual(calls);
  expect(deleteTask).toHaveBeenCalledOnce();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByTitle("old completed task")).not.toBeInTheDocument();
});

test("legacy history selected before the first VM list remains readable", async () => {
  current.running = false;
  const vms = deferred<VmInfo[]>();
  vi.mocked(getVms).mockReturnValueOnce(vms.promise);
  vi.mocked(getTaskDetail).mockResolvedValueOnce({ ...detail("legacy"), vm_id: null });
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText("タスク: legacy（完了）");
  await act(async () => vms.resolve([{ id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo]));
  expect(screen.getByText("タスク: legacy（完了）")).toBeVisible();
});

test("the last selected history wins when details arrive out of order", async () => {
  const slow = deferred<TaskDetail>();
  vi.mocked(getTaskHistory).mockResolvedValueOnce([detail("old"), detail("newer")]);
  vi.mocked(getTaskDetail).mockReturnValueOnce(slow.promise).mockResolvedValueOnce(detail("newer"));
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old"));
  fireEvent.click(screen.getByTitle("newer"));
  await screen.findByText("タスク: newer（完了）");
  await act(async () => slow.resolve(detail("old")));
  expect(screen.getByText("タスク: newer（完了）")).toBeVisible();
  expect(screen.queryByText("タスク: old（完了）")).not.toBeInTheDocument();
});

test("a pending history request cannot switch back from the VM the user selected", async () => {
  const slow = deferred<TaskDetail>();
  vi.mocked(getTaskDetail).mockReturnValueOnce(slow.promise);
  vi.mocked(getVms).mockResolvedValueOnce([
    { id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo,
    { id: "second", name: "second", status: "running", kind: "container" } as VmInfo,
  ]);
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  const second = screen.getByRole("button", { name: /second.*起動中/ });
  fireEvent.click(second);
  await act(async () => slow.resolve(detail("old")));
  expect(second.closest(".vm-tab")).toHaveClass("selected");
  expect(screen.queryByText("タスク: old（完了）")).not.toBeInTheDocument();
});

test("legacy history without a VM uses the initial environment once its list arrives", async () => {
  current.running = false;
  const vms = deferred<VmInfo[]>();
  const history = deferred<TaskDetail>();
  vi.mocked(getVms).mockReturnValueOnce(vms.promise);
  vi.mocked(getTaskDetail).mockReturnValueOnce(history.promise);
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  await act(async () => vms.resolve([
    { id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo,
  ]));
  await act(async () => history.resolve({ ...detail("legacy"), vm_id: null }));
  expect(screen.getByText("タスク: legacy（完了）")).toBeVisible();
});

test("an older history refresh cannot resurrect a removed entry", async () => {
  const slow = deferred<TaskHistoryItem[]>();
  vi.mocked(getTaskHistory).mockReturnValueOnce(slow.promise).mockResolvedValueOnce([]);
  render(<Home />);
  await waitFor(() => expect(getTaskHistory).toHaveBeenCalledTimes(1));
  act(() => ws.handler?.({ type: "snapshot", tasks: [] }));
  await screen.findByText("履歴なし");
  await act(async () => slow.resolve([detail("removed")]));
  expect(screen.queryByTitle("removed")).not.toBeInTheDocument();
});

test("finishing a history deletion does not clear a newer selection", async () => {
  const deletion = deferred<{ status: string }>();
  vi.mocked(getTaskHistory).mockResolvedValueOnce([detail("old"), detail("newer")]);
  vi.mocked(getTaskDetail).mockResolvedValueOnce(detail("old")).mockResolvedValueOnce(detail("newer"));
  vi.mocked(deleteTask).mockReturnValueOnce(deletion.promise);
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old"));
  await screen.findByText("タスク: old（完了）");
  fireEvent.click(screen.getByRole("button", { name: "oldを削除" }));
  fireEvent.click(screen.getByTitle("newer"));
  await screen.findByText("タスク: newer（完了）");
  await act(async () => deletion.resolve({ status: "deleted" }));
  expect(screen.getByText("タスク: newer（完了）")).toBeVisible();
});

test("history keeps live controls available and receives live completion", async () => {
  render(<Home />);
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText("COMPLETED");
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  expect(screen.getByRole("textbox")).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "停止" }));
  expect(controlTask).toHaveBeenCalledWith("stop", "desktop", "running", undefined);
  act(() => ws.handler?.({ type: "complete", vm_id: "desktop", success: true }));
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeDisabled());
  expect(screen.getByRole("textbox")).toBeEnabled();
});

test("history restores a limit failure and the usage of all model requests", async () => {
  current.running = false;
  vi.mocked(getTaskDetail).mockResolvedValueOnce({
    id: "old", vm_id: "desktop", instruction: "報告書を保存する", state: "failed",
    success: false, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], actions: [], current_subtask_index: 0, goal: {},
    updated_at: 0, created_at: 0, stop_reason: "token_limit",
    error_message: "トークン使用量の上限に到達しました",
    execution_usage: { requests: 3, input_tokens: 90, output_tokens: 10 },
  });
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  expect(await screen.findByText("トークン使用量の上限に到達しました")).toBeVisible();
  expect(screen.getByText(/モデル3回（入力90\/出力10トークン）/)).toBeVisible();
});

test("history shows the task answer above the log", async () => {
  current.running = false;
  vi.mocked(getTaskDetail).mockResolvedValueOnce({
    ...detail("old"),
    result: [{ summary: "発送待ち0件", data: { count: 0 } }],
  });
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  expect(await screen.findByRole("heading", { name: "実行結果" })).toBeVisible();
  expect(screen.getByText("発送待ち0件")).toBeVisible();
});

test("history restores action failures, bounded reasoning and incomplete cost usage as text", async () => {
  current.running = false;
  const longReason = "判断の記録".repeat(40);
  vi.mocked(getTaskDetail).mockResolvedValueOnce({
    ...detail("old"), instruction: "", state: "custom-state", updated_at: 1,
    subtasks: [{ id: "s1", description: "保存する", expected_outcome: "保存される" }],
    execution_usage: { requests: 4, input_tokens: 20, output_tokens: 10,
      usage_complete: false, estimated_cost_usd: "0.001" },
    decision_calls: 2, decision_escalations: 1,
    actions: [
      { action_type: "left_click", params: {}, description: "保存ボタン", success: true,
        error_message: "", duration_ms: 1, at: 1, reasoning: "保存ボタンを確認", confidence: 0.9 },
      { action_type: "type", params: {}, description: "<script>bad()</script>", success: false,
        error_message: "入力が拒否されました", duration_ms: 1, at: 1, reasoning: longReason, confidence: 0.8 },
      { action_type: "key_press", params: {}, description: "", success: true,
        error_message: "", duration_ms: 1, at: 0, reasoning: "", confidence: 1 },
    ],
  });
  const { container } = render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  expect(await screen.findByText("タスク: (指示なし)（custom-state）")).toBeVisible();
  expect(screen.getByText(/決定2件・退避1件・使用量未確認・推定\$0.001/)).toBeVisible();
  expect(screen.getByText("left_click 保存ボタン").closest(".entry")).toHaveClass("action");
  expect(screen.getByText("type <script>bad()</script> [入力が拒否されました]").closest(".entry")).toHaveClass("error");
  expect(container.querySelector("script")).toBeNull();
  expect(screen.getByText("判断: 保存ボタンを確認")).toBeVisible();
  expect(screen.getByText(`判断: ${longReason.slice(0, 140)}...`)).toBeVisible();
  expect(screen.queryByText(`判断: ${longReason}`)).not.toBeInTheDocument();
  expect(screen.getByText("保存する")).toBeVisible();
});

test("history lookup failure releases the selected deleted record and retains live controls", async () => {
  render(<Home />);
  const item = await screen.findByTitle("old completed task");
  fireEvent.click(item);
  await screen.findByText(/タスク: old completed task/);
  vi.mocked(getTaskDetail).mockRejectedValueOnce(new ApiError(404, "見つかりません"));
  fireEvent.click(item);
  expect(await screen.findByText("タスク詳細の取得に失敗")).toBeVisible();
  expect(screen.queryByText(/タスク: old completed task/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
});

test("deleting an already missing history record completes locally and releases its archived view", async () => {
  vi.mocked(deleteTask).mockRejectedValueOnce(new ApiError(404, "履歴はすでに削除されています"));
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText(/タスク: old completed task/);
  fireEvent.click(screen.getByRole("button", { name: "old completed taskを削除" }));
  await waitFor(() => expect(screen.queryByTitle("old completed task")).not.toBeInTheDocument());
  expect(screen.queryByText(/タスク: old completed task/)).not.toBeInTheDocument();
  expect(deleteTask).toHaveBeenCalledExactlyOnceWith("old");
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("a history deletion failure remains visible after a concurrent history refresh and can be retried", async () => {
  vi.mocked(deleteTask).mockRejectedValueOnce(new ApiError(503, "保存先を確認してください"))
    .mockResolvedValueOnce({ status: "deleted" });
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText(/タスク: old completed task/);
  fireEvent.click(screen.getByRole("button", { name: "old completed taskを削除" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("保存先を確認してください");
  vi.mocked(getTaskHistory).mockResolvedValueOnce([detail("another record")]);
  const running = await getCurrentTask();
  await act(async () => ws.handler?.({ type: "snapshot", tasks: [running] }));
  expect(screen.getByRole("alert")).toHaveTextContent("保存先を確認してください");
  expect(screen.getByTitle("another record")).toBeVisible();
  expect(screen.getByTitle("old completed task")).toBeVisible();
  expect(screen.getByText(/タスク: old completed task/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "old completed taskを削除" }));
  await waitFor(() => expect(screen.queryByTitle("old completed task")).not.toBeInTheDocument());
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(deleteTask).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("button", { name: "停止" })).toBeEnabled();
});

test.each([undefined, 4])("deleting the running task releases its controls before completion (session order: %s)", async order => {
  vi.mocked(deleteTask).mockResolvedValueOnce({ status: "deleted" });
  vi.mocked(getCurrentTask).mockResolvedValue({ session_id: "old", session_order: order, vm_id: "desktop",
    state: "executing", is_running: true, action_count: 0, success_count: 0, failure_count: 0,
    subtasks: [], current_subtask_index: 0 });
  render(<Home />);
  const remove = await screen.findByRole("button", { name: "old completed taskを削除" });
  await waitFor(() => expect(screen.getByRole("button", { name: "停止" })).toBeEnabled());
  expect(screen.getByRole("textbox", { name: "指示" })).toBeDisabled();
  fireEvent.click(remove);
  await waitFor(() => expect(screen.queryByTitle("old completed task")).not.toBeInTheDocument());
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
  act(() => ws.handler?.({ type: "state", session_id: "old", session_order: order, vm_id: "desktop",
    state: "executing", action_count: 0, subtask_index: 0, subtask_count: 0 }));
  expect(screen.getByRole("button", { name: "停止" })).toBeDisabled();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
});

