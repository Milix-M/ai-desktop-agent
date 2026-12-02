import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import TaskResults from "./TaskResults";

const initial = [{ summary: "発送待ち一覧" }];
const raw = '{"task_id":"orders","result":[{"summary":"発送待ち一覧","data":{"番号":9007199254740993}},{"summary":"残り0件","data":null}]}\n';
const createUrl = vi.fn<(blob: Blob) => string>(() => "blob:orders");
const revokeUrl = vi.fn();

beforeEach(() => {
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createUrl;
    static revokeObjectURL = revokeUrl;
  });
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

test("opening JSON once preserves exact digits and copying uses the displayed summaries in order", async () => {
  const user = userEvent.setup();
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(raw));
  const view = render(<TaskResults taskId="orders" outputs={initial} />);
  expect(fetch).not.toHaveBeenCalled();
  const toggle = screen.getByText("JSONを表示・保存");
  await user.click(toggle);
  const save = await screen.findByRole("link", { name: "JSONで保存" });
  expect(save).toHaveAttribute("download", "result-orders.json");
  expect(save).toHaveAttribute("href", "blob:orders");
  expect(fetch.mock.calls[0][0]).toMatch(/\/tasks\/orders\/result\.json$/);
  expect(createUrl.mock.calls[0][0].type).toBe("application/json");
  expect(screen.getByRole("region", { name: "実行結果のJSON" }).textContent).toBe(raw);
  await user.click(screen.getByRole("button", { name: "要約をコピー" }));
  expect(await navigator.clipboard.readText()).toBe("発送待ち一覧\n\n残り0件");
  expect(screen.getByRole("button", { name: "コピーしました" })).toBeVisible();
  await user.click(toggle);
  await user.click(toggle);
  expect(fetch).toHaveBeenCalledOnce();
  view.unmount();
  expect(revokeUrl).toHaveBeenCalledWith("blob:orders");
});

test("a mismatched export can be retried and clipboard denial leaves the summary readable", async () => {
  const user = userEvent.setup();
  vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(new Response(raw.replace('"orders"', '"elsewhere"')))
    .mockResolvedValueOnce(new Response(raw));
  vi.spyOn(navigator.clipboard, "writeText").mockRejectedValueOnce(new Error("denied"));
  render(<TaskResults taskId="orders" outputs={initial} />);
  await user.click(screen.getByRole("button", { name: "要約をコピー" }));
  expect(screen.getByRole("alert")).toHaveTextContent("コピーできませんでした");
  expect(screen.getByText("発送待ち一覧")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "要約をコピー" }));
  expect(await navigator.clipboard.readText()).toBe("発送待ち一覧");
  await user.click(screen.getByText("JSONを表示・保存"));
  expect(await screen.findByRole("alert")).toHaveTextContent("実行結果の応答が不正です");
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "再試行" }));
  expect(await screen.findByRole("link", { name: "JSONで保存" })).toBeVisible();
});

test("copy confirmation returns to the copy action after two seconds", async () => {
  userEvent.setup();
  vi.useFakeTimers();
  try {
    render(<TaskResults taskId="orders" outputs={initial} />);
    const copy = screen.getByRole("button", { name: "要約をコピー" });
    await act(async () => { fireEvent.click(copy); });
    expect(copy).toHaveAccessibleName("コピーしました");
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(copy).toHaveAccessibleName("要約をコピー");
  } finally {
    vi.useRealTimers();
  }
});

test("leaving a task while its export loads discards the late response", async () => {
  const user = userEvent.setup();
  let finish!: (response: Response) => void;
  const fetch = vi.spyOn(globalThis, "fetch").mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const view = render(<TaskResults key="orders" taskId="orders" outputs={initial} />);
  await user.click(screen.getByText("JSONを表示・保存"));
  await waitFor(() => expect(fetch).toHaveBeenCalledOnce());
  view.rerender(<TaskResults key="next" taskId="next" outputs={[{ summary: "次の作業" }]} />);
  expect(fetch.mock.calls[0][1]?.signal?.aborted).toBe(true);
  await act(async () => finish(new Response(raw)));
  expect(screen.getByText("次の作業")).toBeVisible();
  expect(screen.queryByText("発送待ち一覧")).not.toBeInTheDocument();
  expect(createUrl).not.toHaveBeenCalled();
});
