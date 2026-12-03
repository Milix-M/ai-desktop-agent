# XfceでCua Driverを使う

Cua Driverを有効にすると、AIはウィンドウやボタンを名前で選べます。アプリが文書や表をアクセシビリティ機能で公開している場合は、その内容も読み取れます。Linux arm64・x86_64のXfceコンテナが対象です。QEMUとAndroidではVNCを使います。

## 導入する

1. `.env` に `USE_KVM=false` と `CUA_DRIVER_ENABLED=true` を設定し、`./scripts/up.sh` を実行します。
2. 固定desktopにDriverをインストールします。追加コンテナでは対象のコンテナ名を指定して `docker exec --user agent <コンテナ名> install-cua-driver` を実行します。

   ```bash
   docker compose exec --user agent desktop install-cua-driver
   ```

3. Mousepadとファイルマネージャーを開き、「Mousepadに切り替えて、この文書を『作業メモ.txt』として保存して」と指示します。操作履歴の `focus_window` はウィンドウの切り替え、`element_click` は要素のクリックを表します。

Driverに接続できない場合はVNCで作業を続けます。原因は `docker compose logs backend` で確認できます。VNCだけに戻すには `CUA_DRIVER_ENABLED=false` に変更し、再び `./scripts/up.sh` を実行します。

## 作業を依頼する

| 作業 | 指示の例 |
| --- | --- |
| セルへ入力する | 「B2に数量、C2に単価、D2に積の数式を入れて保存して」 |
| 表を照合する | Firefoxで元資料、Calcで出力先を開き、「製品表と入出庫表をSKUで照合し、補充が必要なSKUと数量をCalcに保存して」 |
| 複数の文書を読む | 「4件の議事録を読み、各会議の決定事項・担当者・期限を引き継ぎ文にまとめて」 |
| ファイルを仕分ける | ［ファイルの一括操作］で対象フォルダーを指定し、「規程を読み、受付記録を対応中・完了に移して、件数を返して」 |

Calcでは、前面のシートを一つに特定できると、番地を指定して1回32セルまで入力できます（`write_cells`）。入力後にセルごとの内容を照合します。数式の結果を読み取れないと、そのセルで入力が止まります。該当する番地は履歴で確認してください。保存ダイアログが開いたら次の画面で操作を続けます。

アプリが表として公開しているデータは、見出しを含めて256行・32列・2,048セルまで取得できます。取得した表や文書はタスク内で参照できます。操作履歴では表の照合が `table_query`、Calcへの記入が `table_fill`、フォーカス中の複数行の入力欄への転記が `table_type` です。追加操作を使えない画面では、クリックやキー入力で作業を続けます。

ファイル操作の対象はDocuments配下です。`Documents/April` なら `April` と入力します。空欄にすると一括操作は無効です。API・MCPでは同じ相対パスを `workspace` に指定します。1回に読めるUTF-8文書や移動できるファイルは24件まで、読み込みは合計24,000バイトまでです。一覧は5階層・256件までです。1 MiB以下の移動では内容も照合します。移動先に同名のファイルがあるとそこで止まり、移動済みのファイルは移動先に残ります。

## 配布物

インストーラーは公式リリースのLinux実行ファイル（0.54.0）のSHA-256を照合し、ライセンスとともに `~/.local/share/ai-desktop-agent/` に配置します。画像認識拡張やモデルは含みません。実行ファイルを再配布するときは著作権表示と許諾文を添え、依存部品の条件も確認してください。[同梱ライセンス](../desktop/licenses/Cua-Driver-MIT.txt)・[上流のライセンス](https://github.com/trycua/cua/blob/cua-driver-rs-v0.54.0/legal/LICENSING.md)・[公式リリース](https://github.com/trycua/cua/releases/tag/cua-driver-rs-v0.54.0)
