# Docker・KVMで実デスクトップを検査する

ローカルのLinux Docker Engine（API 1.48以降）とDocker Compose 2.34.0以降が必要です。ブラウザの手動入力を検査するには、ホストにChromiumまたはGoogle Chromeも用意します。

テストはローカルのDockerソケットと一時ディレクトリをマウントし、一時コンテナ・ネットワーク・ボリュームを作成します。マウントの検査では `SYS_ADMIN` とAppArmor制限の解除を使うため、開発用Docker環境で実行してください。リモートDockerは対象外です。

```bash
docker build -t ai-desktop-agent-desktop-smoke desktop
docker build -t ai-desktop-agent-backend-smoke .
docker build -t ai-desktop-agent-qmp-smoke vm
docker build -t ai-desktop-agent-qga-smoke -f tests/integration/qga.Dockerfile .
docker build -t ai-desktop-agent-frontend-smoke frontend
RUN_DESKTOP_SMOKE=1 uv run --frozen pytest -m desktop_integration tests/integration/
```

通常の実デスクトップ検査には、上の5種類のイメージを使います。`RUN_DESKTOP_SMOKE=1` がなければ実デスクトップ検査を、ブラウザがなければ手動入力のブラウザ検査をスキップします。CIはブラウザを確認し、対応下限のCompose 2.34.0を使います。

Firefoxの描画、VNC入力後のファイル内容（日本語・絵文字・長文）、手動入力からの再開、環境間の通信遮断、バックエンド再作成後の復旧、更新後のファイル保持とバックアップの復元を確認します。実LLMの判断精度は定型作業の評価で、KVM上のLinux・Androidの起動は次節の手順で確認します。実機のAndroidはこの検査の対象外です。[モデルを比較する手順](desktop-evaluation.md)を参照してください。

コンテナ内のPythonも測る場合は、ホストとバックエンドイメージのCPUアーキテクチャ・Python ABI・ソースを揃え、未使用の保存先を指定します。

```bash
coverage_root="$(mktemp -d)"
RUN_DESKTOP_SMOKE=1 DESKTOP_CONTAINER_COVERAGE_DIR="$coverage_root/container" \
  uv run --frozen pytest -m desktop_integration tests/integration/
```

指定先に `container.coverage`、`container-coverage.json`、測定データの `raw/` が残ります。強制終了で保存できなかった実行は含みません。ローカルではホストの結果と自動合算せず、CIでは合算した結果を `desktop-coverage` に保存します。

## KVMでゲストの起動とデータの保持を確認する

`/dev/kvm` を使える x86_64 の Linux テスト機に、Docker Compose、uv、sudo を用意します。Ubuntu の検査はホストにイメージ構築用のパッケージをインストールします。Android の検査には `adb` と `mkfs.ext4` も必要です。リポジトリのルートから、確認するゲストのコマンドを実行してください。

```bash
./scripts/check-kvm-guest.sh linux
./scripts/check-kvm-guest.sh android
```

Ubuntu はテンプレートを構築し、KDE の起動と Firefox のバージョンを確認します。Android は Android-x86 9.0-r2 の ISO を取得して SHA-256 を照合し、ホーム画面と初期設定を調べます。どちらも VNC で画面を取得し、ゲストにファイルを書き込みます。同じディスクでコンテナを再作成し、ファイルを読み戻せると成功です。失敗時はログに表示された作業ディレクトリでディスクと起動ファイルを確認できます。

ゲストや起動スクリプトに関わる変更を含む PR では、[Guest boot](../.github/workflows/guest-boot.yml) が両方の検査を実行します。

Dockerを共有して実デスクトップ検査を同時に実行する場合は、`DESKTOP_SMOKE_IMAGE`、`BACKEND_SMOKE_IMAGE`、`QMP_SMOKE_IMAGE`、`QGA_SMOKE_IMAGE`、`FRONTEND_SMOKE_IMAGE` に作業固有のタグを指定し、同じタグでイメージをビルドします。
