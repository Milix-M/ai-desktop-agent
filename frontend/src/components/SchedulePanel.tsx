"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { addSchedule, ApiError, deleteSchedule, getSchedules } from "@/lib/api";
import { forgetTaskSubmission, submissionRetry } from "@/lib/task-submission-retries";
import type { ScheduleEnvironmentKind, TaskSchedule } from "@/lib/types";

const intervals = new Map([[0, "1回のみ"], [86400, "24時間ごと"], [604800, "7日ごと"]]);

const disposableTargets = { container: "コンテナ", qemu: "QEMU VM", android: "Android" };
type Target = "existing" | ScheduleEnvironmentKind;

interface Props {
  vmId: string | null;
  onSelectTask: (taskId: string) => void;
}

export default function SchedulePanel({ vmId, onSelectTask }: Props) {
  const submitting = useRef(false);
  const listRequest = useRef<AbortController | null>(null);
  const [instruction, setInstruction] = useState("");
  const [target, setTarget] = useState<Target>(vmId ? "existing" : "container");
  const targetId = target === "existing" ? vmId : null;
  const targetKind = target === "existing" ? null : target;
  const [when, setWhen] = useState("");
  const [interval, setIntervalValue] = useState(0);
  const [rows, setRows] = useState<TaskSchedule[]>([]);
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    listRequest.current = controller;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const schedules = await getSchedules(controller.signal);
        if (!controller.signal.aborted) {
          setRows(schedules);
          setLoadError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) setLoadError(String(e));
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(refresh, 5000);
      }
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [revision]);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (busy || submitting.current || (!targetId && !targetKind)) return;
    const runAt = Math.floor(new Date(when).getTime() / 1000);
    if (!Number.isFinite(runAt)) {
      setError("未来の日時を指定してください");
      return;
    }
    const payload = JSON.stringify(["schedule", targetId, targetKind, instruction.trim(), runAt, interval]);
    submitting.current = true;
    setBusy(true);
    setError("");
    let requestId: string | null = null;
    try {
      // A reservation can be replayed even after its run time, but only with its original ID.
      const candidate = runAt > Date.now() / 1000
        ? Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("")
        : null;
      requestId = await submissionRetry(payload, candidate);
      if (listRequest.current?.signal.aborted) return;
      if (!requestId) { setError("未来の日時を指定してください"); return; }
      const accepted = await addSchedule(targetId, instruction.trim(), runAt, interval, requestId, targetKind);
      if (listRequest.current?.signal.aborted) return;
      forgetTaskSubmission(requestId);
      listRequest.current?.abort();
      setRows(previous => [...previous.filter(row => row.id !== accepted.id), accepted].sort((a, b) =>
        (a.next_run ?? Number.MAX_SAFE_INTEGER) - (b.next_run ?? Number.MAX_SAFE_INTEGER) || b.run_at - a.run_at));
      setInstruction("");
      setWhen("");
    } catch (e) {
      if (listRequest.current?.signal.aborted) return;
      if (requestId && e instanceof ApiError && [409, 410, 422].includes(e.status)) forgetTaskSubmission(requestId);
      setError(String(e));
    } finally {
      submitting.current = false;
      setBusy(false);
      if (requestId) setRevision(n => n + 1);
    }
  }

  async function remove(id: string) {
    setBusy(true);
    setError("");
    try {
      await deleteSchedule(id);
      listRequest.current?.abort();
      setRows(previous => previous.filter(row => row.id !== id));
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
      setRevision(n => n + 1);
    }
  }

  return (
    <div className="schedule-panel">
      <form onSubmit={save}>
        <label>実行環境<select value={target} disabled={busy} onChange={e => setTarget(e.target.value as Target)}>
          {vmId && <option value="existing">選択中の環境（{vmId}）</option>}
          <optgroup label="実行ごとに作成し、終了後に削除">
            {Object.entries(disposableTargets).map(([kind, label]) =>
              <option key={kind} value={kind}>{label}（使い捨て）</option>)}
          </optgroup>
        </select></label>
        <label>指示<textarea className="instruction-input" value={instruction} required maxLength={20000}
          onChange={e => setInstruction(e.target.value)} disabled={busy} /></label>
        <label>開始日時（{Intl.DateTimeFormat().resolvedOptions().timeZone}）
          <input type="datetime-local" value={when} required disabled={busy} onChange={e => setWhen(e.target.value)} />
        </label>
        <label>繰り返し<select value={interval} disabled={busy} onChange={e => setIntervalValue(Number(e.target.value))}>
          {Array.from(intervals, ([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <button className="submit-btn" disabled={busy || (!targetId && !targetKind) || !when || !instruction.trim()}>予約する</button>
      </form>
      {error && <p role="alert">{error}</p>}
      {loadError && <p role="alert">{loadError}</p>}
      {rows.map(row => (
        <div className="schedule-item" key={row.id}>
          <strong>{row.instruction}</strong>
          <span>{row.vm_kind ? `${disposableTargets[row.vm_kind]}（使い捨て）` : row.vm_id} · {intervals.get(row.interval)}</span>
          <span>{row.preparing ? "環境を準備中" : row.next_run === null ? "予約日時" : "次回"} {new Date((row.next_run ?? row.run_at) * 1000).toLocaleString()}</span>
          {row.last_error && <span>開始失敗 · {row.last_error}</span>}
          <div className="controls">
            {row.last_task_id && <button onClick={() => onSelectTask(row.last_task_id!)}>前回のタスクを見る</button>}
            <button disabled={busy} onClick={() => remove(row.id)}>予約を削除</button>
          </div>
        </div>
      ))}
    </div>
  );
}
