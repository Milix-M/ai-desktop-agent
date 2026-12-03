# HTTP APIとWebSocket

既定の接続先は `http://127.0.0.1:8081` です。APIクライアントは `Authorization: Bearer <接続キー>` を送ります。ブラウザはログイン時に発行されたCookieを使います。API・状態通知・画面配信には認証が必要です。ログイン前でも生存確認とログインは利用できます。[ルート一覧](../src/ai_desktop_agent/server/routes)・[リクエストと応答の型](../src/ai_desktop_agent/server/api_models.py)

## タスクと結果

| 方法とパス | 用途 |
| --- | --- |
| `POST /tasks` | `instruction` に指示を指定します。`vm_id` で対象を選び、既定では実行中のタスクを置き換えます。置き換えを許可しない場合は `replace_running=false` を指定すると、実行中の環境には409を返します。手動入力待ちのタスクは置き換えられません。 |
| `GET /tasks/current` | 現在の状態を取得します。`vm_id` で環境を絞れます。 |
| `POST /tasks/current/pause`、`POST /tasks/current/resume`、`POST /tasks/current/stop` | タスクを一時停止・再開・停止します。`session_id` を添えると対象の切り替わりを検出して409を返します。 |
| `GET /tasks`、`GET /tasks/{task_id}` | 履歴一覧と、操作・判断・実行結果を含む詳細を取得します。 |
| `GET /tasks/{task_id}/result.json` | 実行結果をUTF-8のJSONファイルで取得します。 |
| `DELETE /tasks/{task_id}` | 実行中なら停止し、履歴を削除します。 |

`POST /tasks` には任意の `Idempotency-Key` を付けられます（ASCII英数字・ハイフン・アンダースコアで16〜128文字）。同じキーと内容を再送すると、受付済みのタスクを `replayed=true` で返します。内容が異なる場合や受付処理中は409、元の履歴を削除した後は410です。キーを省略した要求は毎回新しいタスクになります。

## 予約

| 方法とパス | 用途 |
| --- | --- |
| `POST /schedules` | `instruction`、開始日時 `run_at`（Unix秒）、対象を指定します。対象は既存の `vm_id` か、使い捨ての `vm_kind` のいずれかです。 |
| `GET /schedules` | 全予約を取得します。`next_run` は次回日時、`paused` は一時停止状態、`last_task_id` と `last_error` は前回の受付結果です。 |
| `PUT /schedules/{schedule_id}` | 変更後の指示・対象・開始日時・繰り返し・`paused` と、取得した `revision` を送ります。他の変更と競合したら409を返すため、一覧を取得し直します。 |
| `DELETE /schedules/{schedule_id}` | 予約を削除します。 |

`interval` は1回のみなら0（既定）、24時間ごとなら86400、7日ごとなら604800です。`vm_kind` は `container`、`qemu`、`android` から選びます。登録を再送する場合は、同じUUIDを `request_id` に指定して同じ内容を送ります。[予約の停止・再開と実行時刻](schedules.md)

## 作業環境

| 方法とパス | 用途 |
| --- | --- |
| `GET /vms`、`POST /vms` | 環境の一覧を取得・作成します。作成の `kind` は `qemu`（既定）、`container`、`android` です。 |
| `POST /vm-creations`、`GET /vm-creations/{job_id}` | 環境作成を受け付け、進捗と結果を返します。 |
| `POST /vms/{vm_id}/start`、`POST /vms/{vm_id}/stop` | 指定した環境を起動・停止します。 |
| `DELETE /vms/{vm_id}` | 環境を削除します。追加環境のディスクやホームも削除します。 |
| `GET /vm/status`、`POST /vm/restart` | 既定VMの状態を取得します。再起動時は実行中のタスクを停止します。 |

画面からの環境作成には `POST /vm-creations` と `Idempotency-Key` を使います。同じキーと内容なら環境削除後も元の受付を返します。作成状況は `queued`、`running`、`succeeded`、`failed` のいずれかです。作成後は `GET /vms` の `status` と `health` で利用できるかを確認します。作成中または待機中の要求が計8件に達すると429と `Retry-After` を返します。

## 接続と通知

| 方法とパス | 用途 |
| --- | --- |
| `GET /health`、`GET /auth/status` | 生存確認と認証状態の確認 |
| `POST /auth/login`、`POST /auth/logout` | ログインとログアウト |
| `WS /ws`、`WS /vnc/{vm_id}` | 状態・操作ログの通知と画面配信 |

HTTP本文は256 KiBまで、受信時間は5秒までです。WebSocketの受信は1メッセージ1 MiBまでです。タスク投入は全接続で直近60秒に60件、受付処理中は8件までです。超過時は429と `Retry-After` を返します。停止・状態確認・ログアウトはこの投入制限に含みません。
