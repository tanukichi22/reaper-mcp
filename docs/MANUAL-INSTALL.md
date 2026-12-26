# 手動で入れる（開発者・Mac / Linux 向け）

Windows では `install.bat` を使う [QUICKSTART-Windows.md](QUICKSTART-Windows.md) のほうが簡単です。
動作を確かめているのは Windows 11 だけです。

## 導入

[uv](https://docs.astral.sh/uv/) が必要です。リポジトリのフォルダで実行します。

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
uv pip install -e ".[analysis]"   # 任意。analyze_audio で帯域・テンポ・キーも測る（numpy / soundfile）
uv pip install -e ".[transcribe]" --torch-backend=auto  # 任意。参考曲の採譜（GPU の PyTorch）
```

`[analysis]` が無くても `analyze_audio` は出て、ラウドネスとトゥルーピーク（REAPER が測る）は返る。
帯域・テンポ・キーは `skipped` に入れ方を書いて返す。

`[transcribe]` が無いと `analyze_song` / `get_part` は一覧に出ない（`reaper-mcp tools` と `doctor` に入れ方を書く）。
**`uv sync --extra transcribe` や `uv run --extra transcribe` は使わない。** PyPI の CPU 版 torch に置き換わる。
モデルは初回の `analyze_song` で取る。先に取るなら `reaper-mcp download-models`。

ブリッジを REAPER にインストール:

```bash
uv run reaper-mcp install-bridge
```

REAPER で `Actions > Show action list...` を開き、`[New action] > [Load ReaScript...]` で
`Scripts/reaper_mcp_bridge.lua` を読み込んで実行する。
コンソールに `[reaper-mcp] bridge 0.1.0 started` が出れば成功。
もう一度実行するとブリッジが止まる（トグル動作。REAPER 7.03 より前は「ReaScript タスクコントロール」の
ダイアログが出るので「インスタンスを停止」を選ぶ）。

REAPER を起動するたびに実行し直すのが面倒なら、起動時に自動で動かせる
（`Scripts/__startup.lua` に印で挟んだ 3 行を足すだけで、既存の中身には触らない。`--no-autostart` でその 3 行だけ消える）:

```bash
uv run reaper-mcp install-bridge --autostart
```

Windows で後から `install.bat` を実行すると、この設定はフォルダのブリッジを直接読み込む設定に置き換わる。
`uninstall.bat` はどちらの設定も消す。

自動で動いている間にアクションを実行すると、止まらずに起動し直す（古いほうは静かに止まる）。

診断:

```bash
uv run reaper-mcp doctor
```

往復レイテンシの実測:

```bash
uv run reaper-mcp bench -n 100
```

## MCP クライアントへの登録

**venv の python を直接指す。`uv run` では起動しない。**

```bash
claude mcp add reaper -- <このリポジトリ>/.venv/Scripts/python.exe -m reaper_mcp serve
```

`<このリポジトリ>` は clone した場所の絶対パスに置き換える。
`.mcp.json` に書く場合も同じ形にする（PC ごとにパスが違うので、`.mcp.json` はリポジトリに入れていない）。

`uv run reaper-mcp serve` は起動のたびに venv を同期し、`reaper-mcp.exe` を書き直す。
Claude Code と Cursor のように**複数のクライアントが同じ venv を使う**と、
先に起動した側が exe を掴んだままなので後から起動した側が
`os error 32`（ファイルが使用中）→ `MCP error -32000: Connection closed` で落ちる。
`python -m reaper_mcp` は何もインストールしないのでこれが起きない。

編集した Python コードは venv が editable インストール（`uv pip install -e`）なので、
サーバを再起動するだけで反映される。同期は要らない。

## テスト

```bash
uv run pytest
```

REAPER は要らない（`tests/fake_reaper.lua` の上で `bridge.lua` を実際に実行する）。

## 仕組みと速さ

- REAPER 側に置くのは `bridge/reaper_mcp_bridge.lua` だけ。届いた処理を実行して結果を返す
- ツールは Python 側にあり、複数の操作を 1 往復・1 undo にまとめて送る
- 往復の時間は中央値 32 ms、最大 34 ms（REAPER 7.62 / Windows 11 / 100 回）。REAPER がスクリプトを動かす周期（約 33 ms）とほぼ同じ
