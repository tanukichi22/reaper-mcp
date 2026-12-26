# 設定

- [自分の設定を残す](#自分の設定を残す)（いつもの音色、作業の方針）
- [起動オプション](#起動オプション)
- [プロファイル](#プロファイル)（使うツールを絞る）
- [Lua を直接実行する（`reaper_eval`）](#lua-を直接実行するreaper_eval)

## 自分の設定を残す

2 種類ある。

| | FX チェーン | 設定メモ |
|---|---|---|
| 残すもの | 音の状態（プラグインと、その中身） | 方針・希望（「シンセは Massive」など） |
| 作り方 | `save_chain` で保存 | マークダウンを手で書く |
| 置き場所 | `<REAPER リソース>/FXChains/` | `<REAPER リソース>/reaper-mcp/notes/` |

どちらも**各自の PC に保存され、このリポジトリには入らない**。インストール直後は空の状態から始まる。
REAPER のリソースフォルダは Windows なら `%APPDATA%\REAPER`（REAPER の Options → Show REAPER resource path で開ける）。

### FX チェーン

「いつものボーカル」「いつものピアノ」を保存しておき、名前で呼び出せる。

```python
save_chain(track="Vocal", name="vocal", note="自分の声用")  # 保存
add_fx(track="Vox 2", chain="vocal")                        # 呼び出し
find_fx()                                                   # 目次の chains に保存済みの一覧が出る
```

- REAPER の FX チェーン（`.RfxChain`）そのものなので、REAPER のメニューからも読める。
  REAPER で前から保存している FX チェーンも、そのまま `add_fx(chain=)` で使える。
- プラグインの中身ごと保存される。GUI で読み込んだ音色のように、パラメータでは表せないものも戻る。
- この PC に入っていないプラグインを含むチェーンは、何も挿さずにエラーになる（その名前が返る）。

### 設定メモ

作業ごとの方針をマークダウンで書いておくと、AI はその作業のときだけ読む。
`reaper-mcp/notes/mix.md` の例:

```markdown
---
description: ミックス作業の前に読む。FX の選び方と、よく使う設定
---
## EQ
- 基本は Pro-Q 3。ローカットは 12dB/oct から
## コンプ
- ボーカルは chain "vocal"、バスには Pro-C 2 を Glue モードで
```

- サーバの説明文には**目次（名前と `description`）だけ**が載り、本文は AI が `read_notes("mix")` で読む。
  普段かかるトークンは目次の数行だけ。
- `description` に「いつ読むか」を書く。無ければ本文の最初の行が目次に出る。
- 目次はサーバ起動時に作る。**メモを足したらサーバを再起動する**（本文の書き換えはすぐ効く）。

## 起動オプション

AI アプリに登録した起動コマンドの `serve` の後ろに足します。

```bash
reaper-mcp serve --read-only                # 書き込み系を一覧に出さない
reaper-mcp serve --no-render                # render だけ落とす
reaper-mcp serve --profile compose,deliver  # 仕事ごとにツールを絞る（既定 full）
reaper-mcp serve --allow-eval               # reaper_eval（生の Lua）を出す
reaper-mcp tools --profile mix              # その起動オプションで LLM に見えるツールを一覧（REAPER 不要）
```

## プロファイル

| profile | 含むもの（共通機能は `ping` / `get_project_state` / `read_notes` / `check_for_updates` / `project`） |
|---|---|
| `compose` | トラック・MIDI・FX（`find_fx` / `save_chain` 含む）・`transport`・`markers`・スナップショット |
| `mix` | `set_track`・`route`・FX・`write_automation`・`tune`・`analyze_audio`・MIX 解析 5 種・`transport`・スナップショット |
| `edit` | `add_track` / `delete_track`・アイテム 3 つ・`video_fx`・`video_frame`・`transport`・`markers`・スナップショット |
| `deliver` | `render`・`analyze_audio`・`transport`・`markers`・`snapshot` |
| `full`（既定） | 全部 |

`,` で組み合わせられる。「ベースラインを作って書き出して」は `compose,deliver`。
サーバの説明文も出ているツールの分だけになる（一覧に無いツールを説明文が勧めない）。

## Lua を直接実行する（`reaper_eval`）

専用ツールで表せない操作のために、REAPER 内で Lua を実行する。**`--allow-eval` を付けたときだけ出る**
（`--read-only` が付いていれば出ない）。

- 1 回の呼び出しは**必ず** 1 つの undo ブロックになる（読むだけなら履歴は増えない）
- エラーの行番号は渡したコードの行番号で返る（`eval:3:`）
- `reaper.Main_OnCommand` で任意のアクションが走るので、**API 単位の制限はしていない**。
  守りは起動フラグだけ。終わらないループは REAPER ごと止め、外からは止められない
