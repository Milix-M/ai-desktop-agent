# モデル・作業環境・実行上限の設定

設定はリポジトリのルートにある `.env` に書きます。設定項目と記入例は [.env.example](../.env.example) にあります。反映するときは作業を保存してから `./scripts/up.sh` を実行してください。

## LLMを選ぶ

画像入力に対応したモデルを使います。`LLM_PROVIDER` で提供元を選び、モデルを指定する場合は `LLM_MODEL` に名前を書きます。

| 提供元 | `LLM_PROVIDER` | APIキーの設定名 |
| --- | --- | --- |
| OpenAI | `openai` | `OPENAI_API_KEY` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` |
| OpenCode Zen | `opencode` | `OPENCODE_API_KEY` |
| OpenCode Go | `opencode-go` | `OPENCODE_GO_API_KEY` |
| Ollama | `ollama` | 不要 |

Ollamaではモデルを動かすホストで `ollama pull qwen2.5vl:3b` を実行します。`OLLAMA_BASE_URL` にはバックエンドから接続できるURLを `/v1` まで指定してください。同じ管理ネットワーク上のサービス名が `ollama` なら `http://ollama:11434/v1` です。コンテナ内の `localhost` はバックエンド自身を指します。

## 作業環境を選ぶ

| 環境 | 起動条件 |
| --- | --- |
| Xfceコンテナ | KVMは不要です。固定環境に選ぶには `USE_KVM=false` を指定します。 |
| KDEを使うQEMU VM | x86_64ホストに `/dev/kvm` とテンプレートが揃うと自動で選ばれます。ホストにパッケージを導入してテンプレートを作るには `sudo ./vm/build-vm-image.sh` を実行します。 |
| Android-x86 | KVMとAndroidの起動ファイルを用意します。[Androidの準備](../android/README.md) |

既定の自動選択ではQEMUの条件が揃わなければXfceが起動します。`USE_KVM=true` では条件が揃わなければ起動を止めます。追加VMの保存先を検出できない場合は `VM_HOST_DIR` にホスト側のリポジトリの絶対パス、Android ISOには `ANDROID_ISO_HOST` にファイルの絶対パスを指定します。

### コンテナの資源とランタイム

1台の既定値はCPU 2個分、メモリ2 GiB、プロセスとスレッドの合計1,024です。スワップは使いません。`DESKTOP_CPUS` は0.01以上、`DESKTOP_MEMORY_MB` は6以上の整数（MiB）、`DESKTOP_PIDS_LIMIT` は正の整数で指定します。固定desktopには再作成時、追加コンテナには新規作成時に適用します。

gVisorを使う場合はホストに `runsc` を登録し、`DESKTOP_RUNTIME=runsc` を指定します。省略するとDockerの既定値を使います。標準ランタイムを明示する値は `runc` です。[gVisorの設定手順](https://gvisor.dev/docs/user_guide/quick_start/docker/)

## 実行上限を変える

| 設定名 | 既定の上限 |
| --- | --- |
| `TASK_MAX_SECONDS` | タスク全体で1,800秒 |
| `TASK_SUBTASK_TIMEOUT_SECONDS` | サブタスクごとに60秒 |
| `TASK_REQUEST_TIMEOUT_SECONDS` | 1回の応答待ちに120秒 |
| `TASK_MAX_REQUESTS` | 500送信 |
| `TASK_MAX_TOKENS` | 入出力合計100,000トークン |

上限は正数で指定します。推定費用を制限するには `TASK_MAX_COST_USD` と、入出力それぞれ100万トークン当たりのUSD単価 `TASK_INPUT_USD_PER_MILLION`、`TASK_OUTPUT_USD_PER_MILLION` を設定します。複数のモデルを使う場合は各モデルの単価を下回らない値を指定します。使用量を加算するのは応答後なので、トークン数や推定費用は1送信分超えることがあります。[上限に達したときの動作](safety.md#実行と停止)

OpenAI向けの記入例は [.env.example](../.env.example) の「低コスト設定例」にあります。1タスクの上限を推定0.05米ドルに設定する例です。

## 更新する

作業を保存してから `./scripts/up.sh` を実行します。更新中はバックエンドと固定環境が停止します。固定desktopではホームを保存し、旧コンテナのホームを専用ボリュームへ移します。`docker compose up` を直接実行すると、この移行を省略します。[バックアップと復元](workspace-backups.md)
