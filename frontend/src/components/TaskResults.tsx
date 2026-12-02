"use client";

import { useEffect, useState } from "react";
import { getTaskResultFile } from "@/lib/api";
import type { TaskOutput } from "@/lib/types";

export default function TaskResults({ taskId, outputs }: { taskId: string; outputs: TaskOutput[] }) {
  const [file, setFile] = useState<{ text: string; url: string; outputs: TaskOutput[] } | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [copyState, setCopyState] = useState<"idle" | "copying" | "copied" | "failed">("idle");
  const summaries = (file?.outputs ?? outputs).map(output => output.summary);

  useEffect(() => {
    if (attempt === 0) return;
    const controller = new AbortController();
    let url: string | undefined;
    async function load() {
      try {
        const document = await getTaskResultFile(taskId, controller.signal);
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(new Blob([document.text], { type: "application/json" }));
        setFile({ ...document, url });
      } catch (cause) {
        if (!controller.signal.aborted) {
          setError(`JSONを取得できませんでした。 ${cause instanceof Error ? cause.message : String(cause)}`);
        }
      }
    }
    void load();
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [taskId, attempt]);

  useEffect(() => {
    if (copyState !== "copied") return;
    const timer = window.setTimeout(() => setCopyState("idle"), 2000);
    return () => window.clearTimeout(timer);
  }, [copyState]);

  async function copySummary() {
    setCopyState("copying");
    try {
      await navigator.clipboard.writeText(summaries.join("\n\n"));
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
  }

  return (
    <section className="section task-result">
      <header>
        <h2>実行結果</h2>
        <button type="button" onClick={copySummary} disabled={copyState === "copying"} aria-live="polite">
          {copyState === "copied" ? "コピーしました" : "要約をコピー"}
        </button>
      </header>
      {copyState === "failed" && <p role="alert">コピーできませんでした。要約を選択してコピーしてください。</p>}
      {summaries.map((summary, index) => <p key={index}>{summary}</p>)}
      <details onToggle={event => { if (event.currentTarget.open && !attempt) setAttempt(1); }}>
        <summary>JSONを表示・保存</summary>
        {file && <>
          <a href={file.url} download={`result-${taskId}.json`}>JSONで保存</a>
          <pre tabIndex={0} role="region" aria-label="実行結果のJSON">{file.text}</pre>
        </>}
        {attempt > 0 && !file && !error && <p role="status">読み込み中…</p>}
        {error && <div role="alert">
          {error} <button type="button" onClick={() => { setError(""); setAttempt(n => n + 1); }}>再試行</button>
        </div>}
      </details>
    </section>
  );
}
