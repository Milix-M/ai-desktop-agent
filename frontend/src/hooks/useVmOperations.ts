import { useCallback, useEffect, useRef, useState } from "react";
import { createVm, deleteVm, startVm, stopVm } from "@/lib/api";
import type { LogEntry } from "@/lib/types";
import { pendingVmCreations } from "@/lib/vm-creation-retries";

interface VmOperations {
  addLog: (message: string, level: LogEntry["level"], vmId?: string | null) => void;
  refreshVms: () => Promise<void>;
  beginCreation: () => { vmId: string | null; select: (vmId: string) => void };
}

export function useVmOperations({ addLog, refreshVms, beginCreation }: VmOperations) {
  const [creatingVm, setCreatingVm] = useState(false);
  const creationController = useRef<AbortController | null>(null);
  useEffect(() => () => creationController.current?.abort(), []);
  useEffect(() => {
    const pending = pendingVmCreations();
    if (!pending.length) return;
    const controller = new AbortController();
    setCreatingVm(true);
    void Promise.allSettled(pending.map(async (creation) => {
      try {
        const vm = await createVm(creation.name ?? undefined, creation.kind, controller.signal);
        if (controller.signal.aborted) return;
        addLog(`作成結果を確認: ${vm.name}`, "state", vm.id);
        await refreshVms();
      } catch (error) {
        if (!controller.signal.aborted) addLog(`作成結果の確認: ${error instanceof Error ? error.message : String(error)}`, "error");
      }
    })).finally(() => { if (!controller.signal.aborted) setCreatingVm(false); });
    return () => controller.abort();
  }, [addLog, refreshVms]);
  const handleCreateVm = useCallback(async (kind: "qemu" | "container" | "android", name?: string) => {
    if (creationController.current) return;
    const controller = new AbortController();
    creationController.current = controller;
    const selection = beginCreation();
    const kindLabel = kind === "container" ? "コンテナ" : kind === "android" ? "Android" : "VM";
    setCreatingVm(true);
    try {
      const vm = await createVm(name || undefined, kind, controller.signal);
      if (controller.signal.aborted) return;
      addLog(`${kindLabel}作成開始: ${vm.name}`, "action", vm.id);
      await refreshVms();
      if (!controller.signal.aborted) selection.select(vm.id);
    } catch (e: unknown) {
      if (!controller.signal.aborted) addLog(`${kindLabel}作成失敗: ${e instanceof Error ? e.message : String(e)}`, "error", selection.vmId);
    } finally {
      creationController.current = null;
      if (!controller.signal.aborted) setCreatingVm(false);
    }
  }, [addLog, beginCreation, refreshVms]);

  const handleDeleteVm = useCallback(async (vmId: string) => {
    try {
      await deleteVm(vmId);
      addLog(`削除: ${vmId}`, "state", vmId);
      await refreshVms();
    } catch (e: unknown) {
      addLog(`削除失敗: ${e instanceof Error ? e.message : String(e)}`, "error", vmId);
    }
  }, [addLog, refreshVms]);

  const handleStopVm = useCallback(async (vmId: string) => {
    try {
      await stopVm(vmId);
      addLog(`停止: ${vmId}（実行中タスクは停止）`, "state", vmId);
      await refreshVms();
    } catch (e: unknown) {
      addLog(`停止失敗: ${e instanceof Error ? e.message : String(e)}`, "error", vmId);
    }
  }, [addLog, refreshVms]);

  const handleStartVm = useCallback(async (vmId: string) => {
    try {
      await startVm(vmId);
      addLog(`起動: ${vmId}`, "state", vmId);
      await refreshVms();
    } catch (e: unknown) {
      addLog(`起動失敗: ${e instanceof Error ? e.message : String(e)}`, "error", vmId);
    }
  }, [addLog, refreshVms]);

  return { creatingVm, handleCreateVm, handleDeleteVm, handleStartVm, handleStopVm };
}
