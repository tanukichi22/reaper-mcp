# Windows で使う

1. REAPER を閉じます。インストールしたばかりで開いたことがなければ、設定フォルダを作るために一度だけ起動してから閉じてください。ネット接続が必要です。
2. ZIP をすべて展開し、自分が書き込める場所にフォルダを置きます。インストール後は移動しないでください。
3. 通常は **install.bat** をダブルクリックします。採譜も使う場合は代わりに **install_full.bat** を選びます。
4. 完了と表示されたら REAPER を起動します。
5. 同じフォルダに生成された **AI_CONNECT.txt** を設定編集のできる AI に渡し、「このファイルに従って REAPER MCP を登録して、ping で確認して」と依頼します。必要に応じて AI アプリを再起動します。

## インストールの内容

uv がなければこの展開フォルダ直下（`.runtime`）だけに入れ、Python 3.12 と専用環境、MCP、MIX 解析用ライブラリを用意します。既に uv がある場合はそれを再利用し、PATH やグローバル設定は変更しません。
既存の Python 3.12 があればそれを使い、なければ .runtime 内に取得します。新規導入時は REAPER の Scripts/__startup.lua に、このフォルダ内のブリッジを読み込む設定を追加します。`reaper-mcp install-bridge --autostart` の設定が既にあれば、この設定に置き換えます（自分で書いた内容は残ります）。AI の設定ファイルは自動変更しません。
採譜版は追加で PyTorch などと採譜モデルをダウンロードします。通信量、ディスク容量、GPU 環境に注意してください。

採譜モデル・torch / Hugging Face / uv のキャッシュはすべてこのフォルダ配下（`cache`）に収めます（`.reaper-mcp-local` が印）。AI クライアントが venv の python を使う限り、この置き場が自動で使われます。保存先を環境変数で指定している場合はその設定が優先されます。
標準版を入れた後で採譜版を実行しても構いません。VST や REAPER 本体、AI アプリは含まれません。

## 削除手順

1. REAPER と MCP サーバを終了し、AI 側でこのフォルダの reaper 登録を解除します。
2. uninstall.bat を実行して、自動起動の設定を解除します。`install-bridge --autostart` で入れた設定も一緒に消えます。
3. 必要なファイルを退避してから展開フォルダを削除します。再利用した uv と Python は残ります。

先にフォルダを消しても、新規導入したブリッジは次回から起動しません。ただし REAPER の起動設定に読み込みの記述が残ります。Scripts にコピー済みのブリッジ（reaper_mcp_bridge.lua）、通信フォルダ、接続先を記録する mailbox.txt、個人設定は自動削除しません。

## 困ったとき

- 標準の設定先は %APPDATA%\REAPER です。ポータブル版は REAPER の Options → Show REAPER resource path で確認し、展開先で次のように実行します。

      .\install.bat -ResourceDir "D:\REAPER Portable"

- 接続の確認は展開先で .\.venv\Scripts\python.exe -m reaper_mcp doctor を実行します。
- AI_CONNECT.txt は PC ごとのパスを含みます。配布には元の ZIP を使ってください。
