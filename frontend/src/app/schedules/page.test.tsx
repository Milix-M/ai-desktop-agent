import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { TaskSchedule } from "@/lib/types";
import SchedulesPage from "./page";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("manages fixed and disposable reservations, recovers from a conflict and opens the last run", async () => {
  let row: TaskSchedule | null = {
    id: "reservation", instruction: "月次報告", vm_id: "previous-vm", interval: 86400,
    run_at: 4_102_444_200, next_run: 4_102_444_200, last_task_id: "report-task", last_error: null,
  };
  const vm = { id: "desktop", name: "集計環境", status: "running", health: null,
    managed: false, vnc_host: "desktop", vnc_port: 0, ws_port: 0 };
  let vmFailure = true, conflict = true;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/auth/status") return Response.json({ authenticated: true });
    if (path === "/vms") {
      if (vmFailure) { vmFailure = false; return new Response(null, { status: 503 }); }
      return Response.json([vm]);
    }
    if (path === "/schedules") return Response.json(row ? [row] : []);
    expect(path).toBe("/schedules/reservation");
    if (init.method === "DELETE") { row = null; return Response.json({ status: "deleted" }); }
    expect(init.method).toBe("PUT");
    if (conflict) { conflict = false; return Response.json({ detail: "一覧を確認してください" }, { status: 409 }); }
    const update = JSON.parse(String(init.body));
    expect(update.revision).toBe(row?.revision ?? 0);
    row = { ...row!, ...update, revision: update.revision + 1 };
    return Response.json(row);
  }));
  render(<SchedulesPage />);
  expect(await screen.findByRole("heading", { name: "予約管理" })).toBeVisible();
  fireEvent.click(await screen.findByRole("button", { name: "再取得" }));
  expect(await screen.findByRole("option", { name: "集計環境" })).toBeInTheDocument();
  expect(await screen.findByRole("link", { name: "前回のタスクを見る" })).toHaveAttribute("href", "/?task=report-task");

  fireEvent.click(screen.getByRole("button", { name: "編集" }));
  expect(screen.getByLabelText("指示")).toHaveValue("月次報告");
  expect(screen.getByLabelText("実行環境")).toHaveValue("vm:previous-vm");
  fireEvent.click(screen.getByRole("button", { name: "編集を取り消す" }));
  fireEvent.click(screen.getByRole("button", { name: "一時停止" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("一覧を確認してください");
  fireEvent.click(screen.getByRole("button", { name: "一時停止" }));
  fireEvent.click(await screen.findByRole("button", { name: "再開" }));
  await screen.findByRole("button", { name: "一時停止" });

  fireEvent.click(screen.getByRole("button", { name: "編集" }));
  fireEvent.change(screen.getByLabelText("指示"), { target: { value: "更新した報告" } });
  fireEvent.change(screen.getByLabelText("実行環境"), { target: { value: "vm:desktop" } });
  fireEvent.click(screen.getByRole("button", { name: "変更を保存" }));
  await screen.findByText("更新した報告", { selector: "strong" });
  expect(row).toMatchObject({ vm_id: "desktop", vm_kind: null, paused: false, revision: 3 });
  fireEvent.click(screen.getByRole("button", { name: "編集" }));
  fireEvent.change(screen.getByLabelText("実行環境"), { target: { value: "container" } });
  fireEvent.click(screen.getByRole("button", { name: "変更を保存" }));
  await waitFor(() => expect(row).toMatchObject({ vm_id: null, vm_kind: "container", revision: 4 }));
  fireEvent.click(screen.getByRole("button", { name: "編集" }));
  fireEvent.click(screen.getByRole("button", { name: "予約を削除" }));
  expect(await screen.findByText("予約はありません")).toBeVisible();
  expect(screen.queryByRole("heading", { name: "予約を編集" })).not.toBeInTheDocument();
});
