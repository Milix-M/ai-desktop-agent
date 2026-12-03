# テストとCI

バックエンドと画面のテストは、DockerやLLMのAPIキーなしで実行できます。実デスクトップの検査にはDockerを使います。コマンドはリポジトリのルートで実行してください。

## 開発環境を準備する

Python 3.12以降、uv、Node.js 24が必要です。CIと同じPython 3.12を使い、ロックファイルのバージョンで依存をインストールします。

```bash
uv sync --frozen --extra mcp --python 3.12
npm --prefix frontend ci
```

## 変更した箇所を確認する

Pythonの通常テストは検査する機能で分けています。タスク実行は `tests/agent/`、通信と認証は `tests/api/`、モデル応答は `tests/models/`、作業環境は `tests/environments/` にあります。[テスト一覧](../tests)

Docker・ブラウザを使うテストは `tests/integration/`、共有するDockerクライアントの代替実装やモデル応答は `tests/support/` に置きます。画面のテストは対象のコンポーネントやフックの隣にあります。次の例はモデルの確信度と指示入力欄を個別に検査します。

```bash
uv run --frozen --extra mcp pytest tests/models/test_model_response_validation.py -k confidence
npm --prefix frontend test -- src/components/InstructionInput.test.tsx
```

画面を継続して編集する場合は、`npm --prefix frontend run test:watch -- src/components/InstructionInput.test.tsx` で変更のたびに再実行できます。全体を確認するには次を実行します。

```bash
uv run --frozen ruff check src/ tests/ scripts/ci_scope.py
uv run --frozen ruff format --check src/ tests/ scripts/ci_scope.py
uv run --frozen --extra mcp pytest -m 'not desktop_integration' --durations=20
npm --prefix frontend run lint
npm --prefix frontend run typecheck
npm --prefix frontend test
npm --prefix frontend run build
```

## カバレッジと結果を確認する

Pythonでは、実行した行と分岐を測定します。フロントエンドでは行と関数のカバレッジが100%を下回ると検査が失敗します。

```bash
uv run --frozen --extra mcp pytest -m 'not desktop_integration' --cov=ai_desktop_agent --cov-branch --cov-report=xml --cov-report=term-missing
npm --prefix frontend run test:coverage
```

Pythonの結果は `coverage.xml`、画面の結果は `frontend/coverage/` に保存します。Pythonの子プロセスと、画面のテストが読み込まない実装も測定対象です。CIでは `coverage-report` と `frontend-coverage` に保存します。

実際の入力・保存・再接続の確認には[Docker・KVMの検査手順](testing-desktop.md)を使います。モデルの作業結果を比べるには[定型作業の評価](desktop-evaluation.md)を参照してください。

## 依存の脆弱性を確認する

次のBashコマンドで、ロックファイルにある本番用の依存を監査できます。

```bash
audit_requirements="$(mktemp)"
uv export --frozen --no-dev --extra mcp --no-emit-project --output-file "$audit_requirements"
uv run --frozen pip-audit --strict --require-hashes --disable-pip --requirement "$audit_requirements"
rm -f "$audit_requirements"
npm --prefix frontend audit --omit=dev
```

## CIの実行範囲を確認する

[CI](../.github/workflows/ci.yml) は `develop` へのpush、すべてのPR、毎週火曜06:17（JST）に実行します。

| 対象 | 検査 |
| --- | --- |
| `README.md`、`android/README.md`、`docs/` 内のMarkdownだけ | Pythonのlint・整形と、Python・npmの本番依存監査 |
| それ以外の変更を含む場合、変更ファイルが空、定期実行 | 上記に加え、バックエンドのテスト・カバレッジ、画面のlint・型・テスト・ビルド、実デスクトップ検査、本番5イメージのOS監査 |

`All checks passed` は文書だけの変更で予定どおり省略した検査を許容し、変更範囲の取得失敗や必要な検査の失敗・キャンセル・スキップを失敗として扱います。成果物の保存期間は `os-audit` が30日、その他が7日です。`desktop-evaluation` には評価画面や保存成果物が含まれます。

並行してpytestを起動するときは、実行ごとに別の一時ディレクトリを `--basetemp` に指定します。pytestは指定先を削除して作り直します。
