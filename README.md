# AI Desktop Agent

AIに指示を送ると、VMやコンテナ内のデスクトップを操作します。たとえば「発送待ちの件数を確認して、注文番号の一覧を返して」と依頼し、操作画面で進み具合を見たり、あとから履歴で結果を確かめたりできます。

![AI Desktop Agentの操作イメージ](docs/images/readme-hero.png)

## 起動する

Docker Engine（API 1.48以降）、Docker Compose 2.34.0以降、画像入力に対応したモデルを用意します。自分のホストで1人で使うアプリです。

1. リポジトリを取得し、設定ファイルを作ります。

   ```bash
   git clone https://github.com/Milix-M/ai-desktop-agent.git
   cd ai-desktop-agent
   (umask 077; cp -n .env.example .env)
   ```

2. `.env` でモデルの提供元を選びます。OpenAIなら `LLM_PROVIDER=openai` と `OPENAI_API_KEY` を設定します。他の提供元やローカルモデルは[モデルの設定](docs/configuration.md#llmを選ぶ)を参照してください。
3. 起動して接続キーを確認します。`.env` に `AGENT_ACCESS_TOKEN` を設定した場合はその値を使います。

   ```bash
   ./scripts/up.sh
   docker compose exec backend cat /app/data/auth/access-key
   ```

4. [操作画面](http://localhost:3000)に接続キーを入力します。環境のタブを選び、「画面に何が表示されているか確認して」と入力して［実行］を押します。

## できること

| 目的 | 操作方法 |
| --- | --- |
| 指示を送る、途中で手動入力する、結果を保存する | [タスクの操作と履歴](docs/tasks.md) |
| 日時を指定する、繰り返す、画面を起動せず予約を実行する | [予約管理とヘッドレス起動](docs/schedules.md) |
| Calcに入力する、複数の表を照合する、ファイルを仕分ける | [XfceでCua Driverを使う](docs/desktop-tools.md) |
| 外部ツールから依頼する、終了通知を受け取る | [MCPとWebhook](docs/task-integrations.md) |

作業環境はXfceコンテナ、QEMU VM、Android-x86に対応しています。[環境の選び方と実行上限](docs/configuration.md)・[Androidの準備](android/README.md)・[ホームのバックアップと復元](docs/workspace-backups.md)

## 開発者向け

[アーキテクチャ](docs/architecture.md)では指示を受けてからデスクトップを操作し、結果を保存するまでを追えます。[API仕様](docs/api.md)・[テストとCI](docs/testing.md)・[安全性と利用範囲](docs/safety.md)

[MITライセンス](LICENSE)
