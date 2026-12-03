import { useCallback, useState, useRef, type RefObject, type Dispatch, type SetStateAction } from "react";
import { ApiError, deleteTask, getTaskDetail, getTaskHistory } from "@/lib/api";
import type { ServerGeneration } from "@/lib/server-generation";
import type { LogEntry, TaskHistoryItem, TaskOutput } from "@/lib/types";
import { EMPTY_VIEW, historyLog, type VmView } from "@/lib/workspace-view";

export type WorkspaceSelection = { vmId: string | null; taskId: string | null };

interface HistoryOptions {
  mounted: RefObject<boolean>;
  generation: RefObject<ServerGeneration>;
  selectedVmRef: RefObject<string | null>;
  deletedTaskIds: RefObject<Set<string>>;
  setSelection: Dispatch<SetStateAction<WorkspaceSelection>>;
  setVmViews: Dispatch<SetStateAction<Record<string, VmView>>>;
  addLog: (message: string, level: LogEntry["level"], vmId?: string | null) => void;
}

export function useTaskHistory({
  mounted, generation, selectedVmRef, deletedTaskIds, setSelection, setVmViews, addLog,
}: HistoryOptions) {
  const [history, setHistory] = useState<TaskHistoryItem[]>([]);
  const [detailError, setDetailError] = useState<{ taskId: string; message: string } | null>(null);
  const [historyView, setHistoryView] = useState<{
    taskId: string; vmId: string | null; updatedAt: number; result?: TaskOutput[]; view: VmView;
  } | null>(null);
  const selectionVersion = useRef(0);
  const detailRequestId = useRef<string | null>(null);
  const historyLoadVersion = useRef(0);
  const unconfirmedDeletion = useRef<string | null>(null);

  const clearHistoryDetail = useCallback(() => {
    detailRequestId.current = null;
    setHistoryView(null);
  }, []);

  const resetHistory = useCallback(() => {
    // Keep the requested task ID so a new backend can load its own copy of the record.
    selectionVersion.current++;
    unconfirmedDeletion.current = null;
    setHistoryView(null);
    setHistory([]);
    setDetailError(null);
  }, []);

  const showTaskDetail = useCallback(
    async (taskId: string, isCurrent: () => boolean = () => true) => {
      if (!mounted.current) return;
      const requestVersion = ++selectionVersion.current;
      const serverVersion = generation.current.version;
      detailRequestId.current = taskId;
      const requestedVmId = selectedVmRef.current;
      setDetailError(null);
      const relevant = () => mounted.current && requestVersion === selectionVersion.current &&
        serverVersion === generation.current.version &&
        isCurrent();
      try {
        const detail = await getTaskDetail(taskId);
        if (!relevant()) return;
        const vmId = detail.vm_id ?? requestedVmId ?? selectedVmRef.current;
        setSelection((prev) => ({ vmId: vmId ?? prev.vmId, taskId }));
        setHistoryView({
          taskId,
          vmId,
          updatedAt: detail.updated_at,
          result: detail.result,
          view: {
            state: detail.state,
            subtaskCount: detail.subtasks.length,
            subtaskIndex: detail.current_subtask_index,
            subtasks: detail.subtasks.map((s) => ({ id: s.id, description: s.description })),
            logs: historyLog(detail),
          },
        });
      } catch (error) {
        if (relevant()) {
          setDetailError({ taskId,
            message: `詳細を確認できません: ${error instanceof Error ? error.message : String(error)}` });
          if (error instanceof ApiError && error.status === 404) {
            detailRequestId.current = null;
            setSelection((prev) => prev.taskId === taskId ? { ...prev, taskId: null } : prev);
            setHistoryView((prev) => prev?.taskId === taskId ? null : prev);
          }
          addLog("タスク詳細の取得に失敗", "error", requestedVmId);
        }
      }
    },
    [addLog, generation, mounted, selectedVmRef, setSelection]
  );

  const forgetDeletedTask = useCallback((taskId: string) => {
    deletedTaskIds.current.add(taskId);
    if (detailRequestId.current === taskId) {
      selectionVersion.current++;
      detailRequestId.current = null;
    }
    setHistory((prev) => prev.filter((t) => t.id !== taskId));
    setDetailError((prev) => prev?.taskId === taskId ? null : prev);
    setSelection((prev) => prev.taskId === taskId ? { ...prev, taskId: null } : prev);
    setHistoryView((current) => current?.taskId === taskId ? null : current);
    setVmViews((previous) => {
      const next = { ...previous };
      for (const [vmId, view] of Object.entries(previous)) {
        if (view.sessionId === taskId) {
          next[vmId] = {
            ...EMPTY_VIEW,
            workerStopped: true,
            sessionOrder: view.sessionOrder,
            retiredSessionOrder: Math.max(view.sessionOrder ?? 0, view.retiredSessionOrder ?? 0),
            logs: view.logs,
          };
        }
      }
      return next;
    });
  }, [deletedTaskIds, setSelection, setVmViews]);

  const deleteHistoryTask = useCallback(async (taskId: string) => {
    const serverVersion = generation.current.version;
    historyLoadVersion.current++;
    if (detailRequestId.current === taskId) selectionVersion.current++;
    unconfirmedDeletion.current = taskId;
    try {
      await deleteTask(taskId);
    } catch (error) {
      if (!mounted.current || generation.current.version !== serverVersion) return;
      if (!(error instanceof ApiError && error.status === 404)) {
        throw error;
      }
    }
    if (!mounted.current || generation.current.version !== serverVersion) return;
    unconfirmedDeletion.current = null;
    forgetDeletedTask(taskId);
    addLog("履歴を削除", "state");
  }, [addLog, forgetDeletedTask, generation, mounted]);

  const refreshHistory = useCallback(async () => {
    if (!mounted.current) return;
    const requestVersion = ++historyLoadVersion.current;
    const serverVersion = generation.current.version;
    try {
      const response = await getTaskHistory();
      if (!mounted.current || requestVersion !== historyLoadVersion.current || serverVersion !== generation.current.version) return;
      const items = response.filter(item => !deletedTaskIds.current.has(item.id));
      // Keep the retry button when the server deleted the record but its reply was lost.
      const retryId = unconfirmedDeletion.current;
      setHistory(previous => {
        if (!retryId || items.some(item => item.id === retryId)) return items;
        const retryItem = previous.find(item => item.id === retryId);
        return retryItem ? [...items, retryItem] : items;
      });
    } catch {
      // 履歴なしでも継続
    }
  }, [deletedTaskIds, generation, mounted]);

  return {
    history,
    detailError,
    historyView,
    selectionVersion,
    detailRequestId,
    unconfirmedDeletion,
    showTaskDetail,
    forgetDeletedTask,
    refreshHistory,
    resetHistory,
    clearHistoryDetail,
    deleteHistoryTask,
  };
}
