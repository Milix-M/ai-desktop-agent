import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { TaskSchedule } from "@/lib/types";
import { clearTaskSubmissions } from "@/lib/task-submission-retries";
import SchedulePanel from "./SchedulePanel";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function fillSchedule(when: string) {
  fireEvent.change(screen.getByLabelText("指示"), { target: { value: "日次集計" } });
  fireEvent.change(screen.getByLabelText(/開始日時/), { target: { value: when } });
  return screen.getByRole("button", { name: "予約する" });
}

it("can confirm an earlier submission after its due time without accepting a new past-due schedule", async () => {
  const when = "2099-03-10T09:30";
  const due = new Date(when).getTime();
  const clock = vi.spyOn(Date, "now").mockReturnValue(due - 60_000);
  const submissions: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    if (init.method !== "POST") return Response.json([]);
    const payload = JSON.parse(String(init.body));
    submissions.push(payload);
    if (submissions.length === 1) throw new Error("受付応答を受信できませんでした");
    return Response.json({ ...payload, id: payload.request_id, next_run: null, last_error: null, last_task_id: "task-1" });
  }));
  render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  const save = fillSchedule(when);
  fireEvent.click(save);
  expect(await screen.findByRole("alert")).toHaveTextContent("受付応答を受信できませんでした");
  clock.mockReturnValue(due + 60_000);
  fireEvent.change(screen.getByLabelText("指示"), { target: { value: "別の指示" } });
  fireEvent.click(save);
  expect(await screen.findByText("未来の日時を指定してください")).toBeVisible();
  expect(submissions).toHaveLength(1);
  fireEvent.change(screen.getByLabelText("指示"), { target: { value: "日次集計" } });
  fireEvent.click(save);
  await waitFor(() => expect(screen.getByLabelText("指示")).toHaveValue(""));
  expect(submissions).toEqual([submissions[0], submissions[0]]);
});

it("keeps acknowledged additions and deletions visible when the list refresh fails", async () => {
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    if (init.method === "POST") {
      const payload = JSON.parse(String(init.body));
      return Response.json({ ...payload, id: payload.request_id, next_run: payload.run_at, last_error: null, last_task_id: null });
    }
    if (init.method === "DELETE") return Response.json({ status: "deleted" });
    if (++reads === 1) return Response.json([]);
    throw new Error("一覧を更新できませんでした");
  }));
  render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  fireEvent.click(fillSchedule("2099-03-10T09:30"));
  expect(await screen.findByRole("alert")).toHaveTextContent("一覧を更新できませんでした");
  const remove = screen.getByRole("button", { name: "予約を削除" });
  expect(screen.getByText("日次集計")).toBeVisible();
  fireEvent.click(remove);
  await waitFor(() => expect(reads).toBeGreaterThanOrEqual(3));
  expect(remove).not.toBeInTheDocument();
});

it("replaces an already listed reservation in dispatch order when its replay reports completion", async () => {
  const when = "2099-03-10T09:30";
  const due = new Date(when).getTime() / 1000;
  const base = { vm_id: "desk", interval: 0, last_task_id: null, last_error: null };
  const others = [
    { ...base, id: "later", instruction: "明日の予約", run_at: due + 86400, next_run: due + 86400 },
    { ...base, id: "old", instruction: "昨日の予約", run_at: due - 86400, next_run: null },
  ];
  let accepted: TaskSchedule | undefined;
  let replayed = false;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    if (init.method === "POST") {
      const payload = JSON.parse(String(init.body));
      if (!accepted) {
        accepted = { ...base, id: payload.request_id, instruction: payload.instruction, run_at: due, next_run: due };
        throw new Error("受付結果不明");
      }
      expect(payload.request_id).toBe(accepted.id);
      replayed = true;
      return Response.json({ ...accepted, next_run: null, last_task_id: "finished-task" });
    }
    if (replayed) throw new Error("一覧の更新に失敗");
    return Response.json(accepted ? [accepted, ...others] : others);
  }));
  const select = vi.fn();
  const { container } = render(<SchedulePanel vmId="desk" onSelectTask={select} />);
  const names = () => Array.from(container.querySelectorAll(".schedule-item strong"), node => node.textContent);
  const save = fillSchedule(when);
  fireEvent.click(save);
  await waitFor(() => expect(names()).toEqual(["日次集計", "明日の予約", "昨日の予約"]));
  fireEvent.click(save);
  expect(await screen.findByRole("alert")).toHaveTextContent("一覧の更新に失敗");
  expect(names()).toEqual(["明日の予約", "日次集計", "昨日の予約"]);
  fireEvent.click(screen.getByRole("button", { name: "前回のタスクを見る" }));
  expect(select).toHaveBeenCalledWith("finished-task");
});

it("allocates a fresh ID on deliberate resubmission after the previous reservation was deleted", async () => {
  const ids: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    if (init.method !== "POST") return Response.json([]);
    const payload = JSON.parse(String(init.body));
    ids.push(payload.request_id);
    if (ids.length === 1) throw new Error("受付結果不明");
    if (payload.request_id === ids[0]) return Response.json({ detail: "予約は削除済みです" }, { status: 410 });
    return Response.json({ ...payload, id: payload.request_id, next_run: payload.run_at, last_error: null, last_task_id: null });
  }));
  render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  const save = fillSchedule("2099-03-10T09:30");
  fireEvent.click(save);
  expect(await screen.findByRole("alert")).toHaveTextContent("受付結果不明");
  fireEvent.click(save);
  expect(await screen.findByRole("alert")).toHaveTextContent("予約は削除済みです");
  fireEvent.click(save);
  await waitFor(() => expect(screen.getByLabelText("指示")).toHaveValue(""));
  expect(ids).toHaveLength(3);
  expect(ids[1]).toBe(ids[0]);
  expect(ids[2]).not.toBe(ids[0]);
});

it("keeps the VM, local time and retry identity through submission and deletion", async () => {
  const submissions: Record<string, unknown>[] = [];
  const rows: object[] = [];
  let reads = 0;
  let deletes = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    if (init.method === "POST") {
      const payload = JSON.parse(String(init.body));
      submissions.push(payload);
      if (submissions.length === 1) throw new Error("受付結果不明");
      const row = { ...payload, id: payload.request_id, next_run: payload.run_at, last_error: null, last_task_id: null };
      rows.push(row);
      return Response.json(row);
    }
    if (init.method === "DELETE") {
      expect(url).toMatch(new RegExp("/schedules/" + submissions[0].request_id + "$"));
      if (++deletes === 1) return Response.json({ detail: "削除失敗" }, { status: 503 });
      rows.pop();
      return Response.json({ status: "deleted" });
    }
    if (++reads === 1) throw new Error("読み込み失敗");
    return Response.json(rows);
  }));
  const view = render(<SchedulePanel vmId={null} onSelectTask={vi.fn()} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("読み込み失敗");
  const form = screen.getByRole("button", { name: "予約する" }).closest("form")!;
  fireEvent.submit(form);
  view.rerender(<SchedulePanel vmId="desktop-2" onSelectTask={vi.fn()} />);
  fireEvent.change(screen.getByLabelText("実行環境"), { target: { value: "existing" } });
  fireEvent.change(screen.getByLabelText("指示"), { target: { value: " 件数を確認 " } });
  const date = screen.getByLabelText(/開始日時/);
  fireEvent.change(date, { target: { value: "2000-01-01T09:30" } });
  fireEvent.submit(form);
  expect(await screen.findByText("未来の日時を指定してください")).toBeVisible();
  fireEvent.change(date, { target: { value: "2099-03-10T09:30" } });
  fireEvent.change(screen.getByLabelText("繰り返し"), { target: { value: "604800" } });
  fireEvent.submit(form);
  expect(await screen.findByText(/受付結果不明/)).toBeVisible();
  fireEvent.submit(form);
  expect(await screen.findByText("件数を確認", { selector: ".schedule-item strong" })).toBeVisible();
  expect(submissions).toHaveLength(2);
  expect(submissions[1]).toEqual(submissions[0]);
  expect(submissions[0]).toMatchObject({
    vm_id: "desktop-2", run_at: new Date("2099-03-10T09:30").getTime() / 1000,
    interval: 604800, instruction: "件数を確認",
  });
  const remove = await screen.findByRole("button", { name: "予約を削除" });
  fireEvent.click(remove);
  expect(await screen.findByText(/削除失敗/)).toBeVisible();
  fireEvent.click(remove);
  await waitFor(() => expect(remove).not.toBeInTheDocument());
});

it("shows the last dispatch outcome after reopening schedules", async () => {
  const row = { id: "one", vm_id: "desk", instruction: "画面確認", run_at: 100, interval: 0, next_run: null };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([
    { ...row, last_task_id: "task-1", last_error: null },
    { ...row, id: "two", last_task_id: null, last_error: "この環境で別のタスクを実行中です" },
  ])));
  const select = vi.fn();
  render(<SchedulePanel vmId="desk" onSelectTask={select} />);
  fireEvent.click(await screen.findByRole("button", { name: "前回のタスクを見る" }));
  expect(select).toHaveBeenCalledWith("task-1");
  expect(screen.getByText(/開始失敗 · この環境で別のタスクを実行中です/)).toBeVisible();
});

it("rejects a mismatched registration receipt", async () => {
  const { addSchedule } = await import("@/lib/api");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({})));
  await expect(addSchedule("desktop", "画面確認", 100, 0, "expected")).rejects.toThrow("受付結果");
});

it.each([["container", "コンテナ"], ["qemu", "QEMU VM"], ["android", "Android"]])(
  "schedules a new %s without a selected environment", async (kind, label) => {
    const rows: object[] = [];
    vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method !== "POST") return Response.json(rows);
      const body = JSON.parse(String(init.body));
      expect(body).toMatchObject({ vm_id: null, vm_kind: kind });
      const row = { ...body, id: body.request_id, next_run: body.run_at, preparing: true, last_error: null, last_task_id: null };
      rows.push(row);
      return Response.json(row);
    }));
    render(<SchedulePanel vmId={null} onSelectTask={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("実行環境"), { target: { value: kind } });
    fireEvent.change(screen.getByLabelText("指示"), { target: { value: "集計" } });
    fireEvent.change(screen.getByLabelText(/開始日時/), { target: { value: "2099-03-10T09:30" } });
    fireEvent.click(screen.getByRole("button", { name: "予約する" }));
    expect(await screen.findByText(label + "（使い捨て） · 1回のみ")).toBeVisible();
    expect(screen.getByText(/^環境を準備中/)).toBeVisible();
  },
);

it.each([false, true])("reopening after a lost schedule receipt replays one reservation (already due: %s)", async expired => {
  const when = "2099-10-08T10:00";
  const due = new Date(when).getTime();
  const clock = vi.spyOn(Date, "now").mockReturnValue(due - 60_000);
  const accepted = new Map<string, object>();
  const ids: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    if (init.method !== "POST") return Response.json([...accepted.values()]);
    const payload = JSON.parse(String(init.body));
    ids.push(payload.request_id);
    const row = { ...payload, id: payload.request_id, next_run: payload.run_at, last_error: null, last_task_id: null };
    accepted.set(row.id, row);
    if (ids.length === 1) throw new Error("登録後に接続が切れました");
    return Response.json(row);
  }));
  const first = render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  fireEvent.click(fillSchedule(when));
  expect(await screen.findByRole("alert")).toHaveTextContent("登録後に接続が切れました");
  first.unmount();
  if (expired) clock.mockReturnValue(due + 1000);
  render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  fireEvent.click(fillSchedule(when));
  await waitFor(() => expect(screen.getByLabelText("指示")).toHaveValue(""));
  expect(ids).toEqual([ids[0], ids[0]]);
  expect(accepted.size).toBe(1);
});

it.each([false, true])("handles a successful acknowledgement after the panel closes (explicit logout: %s)", async logout => {
  const when = "2099-11-08T10:00";
  const accepted = new Set<string>();
  const ids: string[] = [];
  let acknowledge!: () => void;
  const delayed = new Promise<void>(resolve => { acknowledge = resolve; });
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    if (init.method !== "POST") return Response.json([]);
    const payload = JSON.parse(String(init.body));
    ids.push(payload.request_id);
    accepted.add(payload.request_id);
    if (ids.length === 1) await delayed;
    return Response.json({ ...payload, id: payload.request_id, next_run: payload.run_at, last_error: null, last_task_id: null });
  }));
  const first = render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  fireEvent.click(fillSchedule(when));
  await waitFor(() => expect(accepted.size).toBe(1));
  first.unmount();
  if (logout) clearTaskSubmissions();
  await act(async () => { acknowledge(); });
  render(<SchedulePanel vmId="desk" onSelectTask={vi.fn()} />);
  fireEvent.click(fillSchedule(when));
  await waitFor(() => expect(screen.getByLabelText("指示")).toHaveValue(""));
  expect(ids).toHaveLength(2);
  expect(accepted.size).toBe(logout ? 2 : 1);
});
