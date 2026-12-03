# アーキテクチャ

タスクを実行するのはFastAPIバックエンドです。Next.jsの画面は指示を送って進み具合を表示します。予約の時刻を監視する処理もバックエンドにあるため、ヘッドレス起動では画面のサービスを停止できます。

```mermaid
flowchart LR
    UI["ブラウザ"] -->|"画面を取得"| Web["Next.js · 3000"]
    UI -->|"HTTP・状態通知・noVNC"| API["FastAPI · 8081"]
    API --> Intake
    Intake --> Session["TaskSession"]
    Scheduler["予約スケジューラ"] --> Intake["タスク受付"]
    Session <-->|"画面・次の操作"| Model["モデル"]
    Session -->|"VNC／Cua Driver"| Guest["作業環境"]
    API --> Pool["VmPool"]
    Pool -->|"Docker API"| Guest
    Session --> History["タスク履歴 · JSON"]
    Scheduler <--> DB["予約 · SQLite"]
```

## 指示が実行結果になるまで

1. **受付**　ブラウザやMCPクライアントがタスクを投入します。バックエンドは対象環境が使えるか確認し、受付と開始順を保存します。予約の時刻が来たときも同じタスク受付処理を使います。[タスク受付の実装](../src/ai_desktop_agent/server/task_submission.py)・[APIと再送](api.md)
2. **計画**　`TaskSession` が指示をサブタスクに分けます。モデルは現在の画面と直近の操作履歴を基に次の操作を選びます。[セッションの開始・停止](../src/ai_desktop_agent/server/session.py)・[操作の選択](../src/ai_desktop_agent/server/session_phases/selection.py)・[状態遷移](../src/ai_desktop_agent/agent/state.py)
3. **操作と検証**　実行器が引数を検証した操作を作業環境へ送ります。座標が曖昧なら拡大画像で再判断します。サブタスクの完了宣言は、期待した結果が画面や読み戻した値で確認できたときに受け入れます。未達なら回復や再計画に進みます。[操作の実行](../src/ai_desktop_agent/server/session_phases/execution.py)・[完了判定](../src/ai_desktop_agent/server/session_phases/verification.py)・[回復](../src/ai_desktop_agent/server/session_phases/recovery.py)
4. **保存と通知**　バックエンドが状態・操作・結果を履歴に保存し、WebSocketで画面に通知します。再接続した画面は全環境の状態を取得し、バックエンドの起動ID、タスクの開始順、更新番号で古い通知を除きます。[履歴レコードの生成](../src/ai_desktop_agent/server/session_record.py)・[状態通知](../src/ai_desktop_agent/server/task_events.py)・[再接続時の画面更新](../frontend/src/lib/workspace-view.ts)

## 意思決定層

通常はLLMが指示を解釈し、次の操作、完了、失敗後の対応を判断します。決定モデルを有効にすると、サブタスクの完了と回復方法は決定モデルが判断します。完了の判定結果が中間帯にある場合や応答が不正な場合は、残りの予算内でLLMに判断を戻します。[指示文](../src/ai_desktop_agent/agent/llm/prompts.py)・[モデルへの送信と再試行](../src/ai_desktop_agent/agent/llm/chat_transport.py)・[決定モデルの設定と評価](research/clef.md)

クリックやキー入力は、どのアプリでも共通です。Xfceでは、前面のウィンドウが公開する文書・表・編集欄から利用できる操作を決め、その画面で使える参照と操作方法をモデルに渡します。セル編集のようにアプリ固有の手順で結果を照合する場合は、対応する実装が対象を確認します。[画面の観測](../src/ai_desktop_agent/vm/cua.py)・[モデルに渡す操作](../src/ai_desktop_agent/agent/llm/target_tools.py)・[Calcのセル照合](../src/ai_desktop_agent/vm/calc.py)

モデルの再試行や決定モデルの呼び出しも同じ実行予算を使います。手動入力待ちではモデルへの画面送信を止め、利用者が再開を許可した後で次の画面を取得します。[実行予算](../src/ai_desktop_agent/agent/budget.py)

## VM操作

バックエンドは管理ネットワークと作業環境ごとの専用ネットワークに接続します。APIは管理用IPで待ち受けます。ブラウザの画面接続もバックエンドを経由し、VNCとADBはDocker内部で使います。[Compose構成](../docker-compose.yml)・[環境の作成・停止](../src/ai_desktop_agent/server/vm_pool.py)・[コンテナの検出](../src/ai_desktop_agent/server/vm_discovery.py)・[ホストの保存先](../src/ai_desktop_agent/server/vm_host_paths.py)・[環境情報の保存](../src/ai_desktop_agent/server/vm_metadata.py)

| 作業環境 | 操作と保存先 |
| --- | --- |
| Xfceコンテナ | TigerVNCで画面と入力を扱います。Cua Driverを有効にすると、ウィンドウやセルも指定できます。ホームは環境専用のボリュームに保存します。 |
| QEMU VM | KDEをVNCで操作します。固定VMは `vm/instances/default.qcow2`、追加VMは `vm/overlays/環境ID/disk.qcow2` を使います。QMPはVMの制御、QGAはゲストの診断に使います。 |
| Android-x86 | QEMU上のAndroidをVNCで操作します。初期設定にはADBを使います。[起動ファイルとデータの保存先](../android/README.md) |

## 再起動後に残るもの

| 保存先 | 内容と再起動時の扱い |
| --- | --- |
| `data/tasks/`、`data/task-order.json` | 指示、操作、完了判定、結果、使用量と開始順。実行途中だったタスクは中断として記録します。 |
| `data/schedules/tasks.db` | 予約日時、繰り返し、一時停止状態、前回のタスクIDと使い捨て環境の割当。再起動後に予約の監視を再開します。 |
| `data/submissions/`、`data/vm-creations/` | 同じ要求を再送したとき、以前のタスクや環境作成の受付を見つけるための記録です。 |
| `data/vms.json`、`data/auth/access-key` | 環境の割当情報と自動生成した接続キー。ブラウザのログインセッションは再起動で失効します。 |

同じ保存先を使えるバックエンドは1プロセスです。JSONの履歴は一時ファイルに書いて置き換え、ディスクへ同期します。履歴を保存できないときは、次の操作を止めます。作業環境内のファイルはタスク履歴と別に管理します。[予約スケジューラ](../src/ai_desktop_agent/server/schedules.py)・[ホームのバックアップ](workspace-backups.md)・[運用上の制限](production-readiness.md)
