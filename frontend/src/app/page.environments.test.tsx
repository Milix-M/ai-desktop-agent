import { current, ws, detail, deferred } from "@/test/workspace";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import Home from "./page";
import { createTask, createVm, getTaskDetail, getVms } from "@/lib/api";
import { vmCreationRetry } from "@/lib/vm-creation-retries";
import type { TaskDetail, VmInfo } from "@/lib/types";

test.each(["starting", "unhealthy"])("task input waits for VM readiness: %s", async (initialHealth) => {
  current.running = false;
  let health = initialHealth;
  let poll: (() => void) | undefined;
  const previous = vi.mocked(getVms).getMockImplementation();
  const interval = globalThis.setInterval;
  const clock = vi.spyOn(globalThis, "setInterval").mockImplementation((callback, delay, ...args) => {
    if (delay === 15000) poll = callback as () => void;
    return interval(callback, delay, ...args);
  });
  vi.mocked(getVms).mockImplementation(async () => [{ id: "desktop", name: "desktop", status: "running",
    health, kind: "container", managed: false, vnc_port: 0, ws_port: 0, vnc_host: "desktop" }]);
  try {
    render(<Home />);
    const input = await screen.findByRole("textbox", { name: "指示" });
    await screen.findByText(initialHealth === "starting" ? /コンテナ・準備中/ : /コンテナ・接続異常/);
    expect(input).toBeDisabled();
    expect(createTask).not.toHaveBeenCalled();
    health = "healthy";
    await act(async () => poll?.());
    await waitFor(() => expect(input).toBeEnabled());
  } finally {
    clock.mockRestore();
    if (previous) vi.mocked(getVms).mockImplementation(previous);
  }
});

test("a pending VM creation is restored without changing the selected environment", async () => {
  vmCreationRetry("作成中の環境", "container");
  const created = deferred<VmInfo>();
  vi.mocked(createVm).mockReturnValueOnce(created.promise);
  render(<Home />);
  await waitFor(() => expect(createVm).toHaveBeenCalledWith("作成中の環境", "container", expect.any(AbortSignal)));
  for (const button of await screen.findAllByRole("button", { name: /作成中/ })) expect(button).toBeDisabled();
  await act(async () => created.resolve({ id: "desk-new", name: "作成中の環境", status: "creating", health: null, kind: "container", managed: true, vnc_host: "desk-new", vnc_port: 0, ws_port: 0 }));
  await waitFor(() => expect(screen.queryAllByRole("button", { name: /作成中\.\.\./ })).toHaveLength(0));
  expect(screen.getByText("desktop", { selector: ".vm-tab-name" }).closest(".vm-tab")).toHaveClass("selected");
  expect(getVms).toHaveBeenCalled();
});

test.each([false, true])("VM polling preserves archived history (environment initially present: %s)", async (present) => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  try {
    current.running = false;
    const desktop = { id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo;
    const archived = { id: "archived", name: "archived", status: "running", kind: "container" } as VmInfo;
    vi.mocked(getVms).mockResolvedValueOnce(present ? [desktop, archived] : [desktop]).mockResolvedValueOnce([desktop]);
    vi.mocked(getTaskDetail).mockResolvedValueOnce({ ...detail("archived task"), vm_id: "archived" });
    render(<Home />);
    await screen.findByRole("button", { name: /desktop.*起動中/ });
    fireEvent.click(await screen.findByTitle("old completed task"));
    await screen.findByText("タスク: archived task（完了）");
    await act(async () => vi.advanceTimersByTimeAsync(15000));
    expect(screen.getByText("タスク: archived task（完了）")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "指示" })).toBeDisabled();
  } finally { vi.useRealTimers(); }
});

test("a late initial VM list cannot switch away from an archived history selection", async () => {
  current.running = false;
  const vms = deferred<VmInfo[]>();
  vi.mocked(getVms).mockReturnValueOnce(vms.promise);
  vi.mocked(getTaskDetail).mockResolvedValueOnce({ ...detail("archived task"), vm_id: "archived" });
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText("タスク: archived task（完了）");
  await act(async () => vms.resolve([{ id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo]));
  expect(screen.getByText("タスク: archived task（完了）")).toBeVisible();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeDisabled();
});

test("VM polling still replaces a removed live environment when no history is open", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  try {
    current.running = false;
    const desktop = { id: "desktop", name: "desktop", status: "running", kind: "container" } as VmInfo;
    const second = { ...desktop, id: "second", name: "second" };
    vi.mocked(getVms).mockResolvedValueOnce([desktop, second]).mockResolvedValueOnce([second]);
    render(<Home />);
    const first = await screen.findByRole("button", { name: /desktop.*起動中/ });
    expect(first.closest(".vm-tab")).toHaveClass("selected");
    await act(async () => vi.advanceTimersByTimeAsync(15000));
    expect(screen.getByRole("button", { name: /second.*起動中/ }).closest(".vm-tab")).toHaveClass("selected");
    expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
  } finally { vi.useRealTimers(); }
});

test("choosing a live environment after archived history clears the history selection", async () => {
  current.running = false;
  vi.mocked(getTaskDetail).mockResolvedValueOnce({ ...detail("archived task"), vm_id: "archived" });
  render(<Home />);
  await screen.findByRole("button", { name: /desktop.*起動中/ });
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText("タスク: archived task（完了）");
  fireEvent.click(screen.getByRole("button", { name: /desktop.*起動中/ }));
  expect(screen.queryByText("タスク: archived task（完了）")).not.toBeInTheDocument();
  expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
});

test("a successful VM list taking longer than the poll interval still enables its environment", async () => {
  vi.useFakeTimers();
  try {
    current.running = false;
    const vm = { id: "desktop", name: "遅延環境", status: "running", health: "healthy", kind: "container" } as VmInfo;
    vi.mocked(getVms).mockImplementation(() => new Promise(resolve => {
      setTimeout(() => resolve([vm]), 18000);
    }));
    await act(async () => { render(<Home />); });
    await act(async () => { await vi.advanceTimersByTimeAsync(18000); });
    expect(screen.getByRole("button", { name: /遅延環境.*起動中/ })).toBeVisible();
    expect(screen.getByRole("textbox", { name: "指示" })).toBeEnabled();
  } finally { vi.useRealTimers(); }
});

test("a task finishing during environment creation refreshes its open report without taking over navigation", async () => {
  current.running = false;
  const creation = deferred<VmInfo>();
  const result = deferred<TaskDetail>();
  const second = { id: "new-vm", name: "新環境", kind: "container", status: "running" } as VmInfo;
  const primary = { ...second, id: "desktop", name: "desktop" };
  vi.mocked(getVms).mockResolvedValue([primary, second]);
  vi.mocked(createVm).mockReturnValueOnce(creation.promise);
  vi.mocked(getTaskDetail).mockResolvedValueOnce({ ...detail("old"), instruction: "集計", state: "executing", success: null })
    .mockReturnValueOnce(result.promise);
  render(<Home />);
  fireEvent.click(await screen.findByTitle("old completed task"));
  await screen.findByText("タスク: 集計（executing）");
  fireEvent.click(screen.getByRole("button", { name: "+ コンテナ追加" }));
  fireEvent.click(screen.getByRole("button", { name: "作成する" }));
  await waitFor(() => expect(createVm).toHaveBeenCalledOnce());
  act(() => ws.handler?.({ type: "complete", session_id: "old", vm_id: "desktop", success: true }));
  expect(getTaskDetail).toHaveBeenCalledTimes(2);
  await act(async () => creation.resolve(second));
  expect(screen.getByRole("button", { name: /新環境.*起動中/ }).closest(".vm-tab")).toHaveClass("selected");
  await act(async () => result.resolve({ ...detail("old"), instruction: "集計" }));
  expect(screen.getByRole("button", { name: /新環境.*起動中/ }).closest(".vm-tab")).toHaveClass("selected");
});
