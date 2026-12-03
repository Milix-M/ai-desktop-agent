"use client";

import Link from "next/link";
import { useEffect, useState, type ReactNode } from "react";
import AuthGate from "@/components/AuthGate";
import SchedulePanel from "@/components/SchedulePanel";
import { getVms } from "@/lib/api";
import { clearTaskSubmissions } from "@/lib/task-submission-retries";
import type { VmInfo } from "@/lib/types";

function ScheduleManager({ actions }: { actions: ReactNode }) {
  const [vms, setVms] = useState<VmInfo[]>([]);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let current = true;
    getVms().then(items => {
      if (current) { setVms(items); setError(""); }
    }).catch(() => { if (current) setError("既存の環境を取得できませんでした"); });
    return () => { current = false; };
  }, [attempt]);

  return <main className="schedule-manager">
    <header><Link href="/">デスクトップに戻る</Link>{actions}</header>
    <h1>予約管理</h1>
    {error && <p role="alert">{error} <button onClick={() => setAttempt(n => n + 1)}>再取得</button></p>}
    <SchedulePanel vmId={null} vms={vms} />
  </main>;
}

export default function SchedulesPage() {
  return <AuthGate onLogout={clearTaskSubmissions}>{actions => <ScheduleManager actions={actions} />}</AuthGate>;
}
