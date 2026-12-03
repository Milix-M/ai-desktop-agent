import type { LogEntry, ManualInputRequest, SubtaskInfo, TaskDetail, TaskStatus } from "@/lib/types";

let logIdCounter = 0;

export function nextLogId() {
  return logIdCounter++;
}

export function timeStr(): string {
  return new Date().toLocaleTimeString("ja-JP", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

function epochStr(epochSec: number): string {
  if (!epochSec) return "--:--";
  return new Date(epochSec * 1000).toLocaleTimeString("ja-JP", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

const STATE_LABEL: Record<string, string> = {
  completed: "完了",
  failed: "失敗",
  interrupted: "中断（サーバー再起動）",
};

export interface VmView {
  sessionId?: string | null;
  revision?: number;
  sessionOrder?: number;
  retiredSessionOrder?: number;
  workerStopped?: boolean;
  state: string;
  subtaskIndex: number;
  subtaskCount: number;
  subtasks: SubtaskInfo[];
  logs: LogEntry[];
  manualInput?: ManualInputRequest | null;
}

export const EMPTY_VIEW: VmView = {
  state: "idle",
  subtaskIndex: 0,
  subtaskCount: 0,
  subtasks: [],
  logs: [],
};

export function isActiveState(state: string): boolean {
  return ["understanding", "planning", "executing", "waiting", "verifying", "recovering",
    "paused", "awaiting_user"].includes(state);
}

export function isOlderView(current: VmView, patch: Partial<VmView>): boolean {
  if (patch.sessionId === undefined) return false;
  if (patch.sessionId === current.sessionId && current.workerStopped &&
      patch.state && isActiveState(patch.state)) return true;
  if (patch.sessionId !== current.sessionId) {
    const order = patch.sessionOrder ?? 0;
    const currentOrder = Math.max(current.sessionOrder ?? 0, current.retiredSessionOrder ?? 0);
    if (order || currentOrder) return order <= currentOrder;
  }
  return Boolean(patch.sessionId && patch.sessionId === current.sessionId &&
    patch.revision !== undefined && current.revision !== undefined &&
    patch.revision < current.revision);
}

export function snapshotView(task: TaskStatus): Omit<VmView, "logs"> {
  return {
    sessionId: task.session_id,
    revision: task.revision,
    sessionOrder: task.session_order,
    state: !task.is_running && isActiveState(task.state) ? "idle" : task.state,
    subtaskIndex: task.current_subtask_index,
    subtaskCount: task.subtasks.length,
    subtasks: task.subtasks,
    manualInput: task.manual_input ?? null,
    workerStopped: !task.is_running,
  };
}


export function historyLog(detail: TaskDetail): LogEntry[] {
  return [
    {
      id: nextLogId(),
      time: epochStr(detail.updated_at),
      message: `タスク: ${detail.instruction || "(指示なし)"}（${
        STATE_LABEL[detail.state] ?? detail.state
      }）`,
      level: "state",
    },
    {
      id: nextLogId(),
      time: epochStr(detail.updated_at),
      message:
        `使用量: モデル${detail.execution_usage?.requests ?? detail.llm_calls ?? 0}回` +
        `（入力${detail.execution_usage?.input_tokens ?? detail.prompt_tokens ?? 0}` +
        `/出力${detail.execution_usage?.output_tokens ?? detail.completion_tokens ?? 0}トークン）` +
        `・決定${detail.decision_calls ?? 0}件・退避${detail.decision_escalations ?? 0}件` +
        (detail.execution_usage?.usage_complete === false ? "・使用量未確認" : "") +
        (detail.execution_usage?.estimated_cost_usd != null
          ? `・推定$${detail.execution_usage.estimated_cost_usd}` : ""),
      level: "state",
    },
    ...(detail.error_message ? [{
      id: nextLogId(),
      time: epochStr(detail.updated_at),
      message: detail.error_message,
      level: "error" as const,
    }] : []),
    ...detail.actions.flatMap((a) => {
      const main = {
        id: nextLogId(),
        time: epochStr(a.at),
        message: `${a.action_type} ${a.description || ""}${
          a.error_message ? ` [${a.error_message}]` : ""
        }`,
        level: (a.success ? "action" : "error") as LogEntry["level"],
      };
      if (a.reasoning) {
        const short =
          a.reasoning.length > 140
            ? a.reasoning.slice(0, 140) + "..."
            : a.reasoning;
        return [
          main,
          {
            id: nextLogId(),
            time: epochStr(a.at),
            message: `判断: ${short}`,
            level: "state" as LogEntry["level"],
          },
        ];
      }
      return [main];
    }),
  ];
}

export function reconcileSnapshot(previous: Record<string, VmView>, tasks: TaskStatus[], through?: number) {
  const present = new Map(tasks.map((task) => [task.vm_id, task]));
  const next = { ...previous };
  for (const [id, current] of Object.entries(previous)) {
    const task = present.get(id);
    const order = Math.max(current.sessionOrder ?? 0, current.retiredSessionOrder ?? 0);
    const confirmed = through === undefined
      ? !task : order <= through;
    const removed = !task || (task.session_id !== current.sessionId &&
      (task.session_order ?? 0) < (current.sessionOrder ?? 0));
    if (confirmed && removed) {
      // Show the surviving record while continuing to reject deleted-task events.
      next[id] = task
        ? { ...EMPTY_VIEW, ...snapshotView(task), retiredSessionOrder: order }
        : { ...EMPTY_VIEW, logs: current.logs, sessionId: null, sessionOrder: order };
    }
    if (confirmed && task && task.session_id === current.sessionId && !task.is_running &&
        isActiveState(current.state)) next[id] = {
      ...current, state: "idle", manualInput: null, workerStopped: true,
    };
  }
  return next;
}
