# ツールの一覧と使い方

普段は AI に言葉で頼めばよく、ここを読む必要はありません。AI がどのツールをどう呼ぶかを詳しく知りたいときの資料です。
使える一覧は `reaper-mcp tools` でも確認できます。

- [一覧](#一覧)
- [トラックの指し方](#トラックの指し方) / [時間の指定](#時間の指定)
- [MIDI の書き方](#midi-の書き方)
- [FX の値の指定](#fx-の値の指定) / [FX・センドのオートメーション](#fxセンドのオートメーション)
- [目標値に合わせる（`tune`）](#目標値に合わせるtune)
- [解析（`analyze_audio`）](#解析analyze_audio) / [ミックスのチェック](#ミックスのチェック)
- 採譜は [TRANSCRIBE.md](TRANSCRIBE.md)、ツールを絞る方法は [SETTINGS.md](SETTINGS.md)

## 一覧

### プロジェクトと再生

| 名前 | 内容 |
|---|---|
| `get_project_state` | 全トラック・テンポ・拍子・カーソル・選択範囲・マーカーを 1 往復で取得 |
| `project` | `save` で保存、`save_as` で別名保存、`open` で開く、`new` で新規作成、`tabs` で開いているタブの一覧、`switch` でタブの切り替え（操作は常に前面のタブに当たる）。別名保存と開くには .rpp の絶対パスを指定。未保存の変更があると開く・新規作成は停止。読み取り専用では非表示 |
| `transport` | 再生・停止・録音、カーソル、タイムセレクション、ループ |
| `set_tempo` | テンポ（BPM）と拍子を変える。`at` で途中変化 |
| `markers` | マーカー／リージョンの追加・削除。`regions_from_folders` でフォルダごとにリージョンを作る |
| `snapshot` | プロジェクトの状態を名前付きで残す・一覧・比較（表示値で差を返す）・削除。`measure` で音の数字も残す。ファイルなので undo では戻らない |
| `restore_snapshot` | スナップショットに戻す。全部でも、トラック単位・種類単位（mix / fx / sends / items / automation / tempo / markers）でもよい。1 undo |

### トラックとルーティング

| 名前 | 内容 |
|---|---|
| `add_track` | トラックを作る（連番・フォルダ可）。`template` で保存済みのトラックテンプレートから作る |
| `set_track` | **複数トラック** × 複数属性をまとめて変更（1 往復・1 undo）。相対指定可。`folder_children` で既存トラックをフォルダの親にする。フリーズ／解除（`freeze`） |
| `delete_track` | トラックを消す（複数まとめて 1 undo） |
| `route` | センドを張る・設定を変える・外す（複数ソース → 1 バス）。`sidechain=true` でサイドチェイン。チャンネル指定（`src_channels` / `dst_channels`） |

### MIDI

| 名前 | 内容 |
|---|---|
| `write_midi` | ノート列を MIDI アイテムとして書く（`replace` / `merge` / `append`）。CC・ピッチベンド・アフタータッチ・プログラムチェンジも同じ配列に書ける |
| `read_midi` | ノート列と CC などを読む。`write_midi` にそのまま渡せる形で返る |
| `edit_midi` | クオンタイズ・移調・ベロシティ・長さを 1 往復で変える。ヒューマナイズ・スケール補正・ストラム・ベロシティの傾斜も。`cc_edit` で CC の値の変更・削除 |

### プラグイン（FX・音源）とオートメーション

| 名前 | 内容 |
|---|---|
| `find_fx` | 入っているプラグインをカテゴリ・メーカー・FX フォルダで探す（引数なしで目次。保存済みの FX チェーンは `chains`、トラックテンプレートは `templates` に出る） |
| `add_fx` | FX を挿す（プリセット・パラメータ設定まで 1 往復・1 undo）。`chain=` で保存済みの FX チェーンを丸ごと挿す。`item` を渡すとそのアイテムだけに掛かる |
| `set_fx` | パラメータ・バイパス・プリセット・並び順を変える／消す。`item` を渡すとそのアイテムだけに掛かる |
| `save_chain` | トラックの FX（楽器を含む）を名前付きの FX チェーンとして保存する。ファイルを書くので undo では戻らない |
| `write_automation` | エンベロープにポイントを書く。トラックとセンドの音量・パン・ミュート、FX のパラメータ |
| `tune` | 1 つのパラメータを、測りながら目標の数字（LUFS・トゥルーピーク・帯域）に合わせる。届かなければ値は変えない |

### オーディオアイテムと映像

| 名前 | 内容 |
|---|---|
| `list_items` | メディアアイテムを絞り込んで一覧する（種別・範囲・名前・選択）。複数テイクなら一覧も返す |
| `add_item` | 音声ファイルを置く（フェード・音量・連続配置まで 1 往復・1 undo） |
| `edit_item` | 位置・長さ・フェード・音量を変える／割る／消す／別トラックへ移す。テイクの切り替え・整理（`active_take` / `takes`）、時間順の一括改名（`rename_from`） |
| `place_manifest` | 効果音のレイヤー構成（フォルダ・FX・素材・マーカー）を JSON 1 つから 1 往復・1 undo で置く |
| `video_fx` | 映像用の FX（REAPER 内蔵の Video Processor）を挿す・変える・読む・消す。EEL2 のコードかプリセットで指定。アイテム・トラック・マスターに掛けられる |
| `video_frame` | 指定した位置の映像を画像で返す（8 か所まで）。書き出しと同じ絵を AI が見て確かめられる。プロジェクトは変えない |

### 書き出しと解析

| 名前 | 内容 |
|---|---|
| `render` | プロジェクトを書き出す。`stems` / `regions` でトラック・リージョンごと、`measure` で書いたファイルの LUFS・トゥルーピーク。`name` でファイル名の付け方、`limits` で許容範囲との照合。**undo では戻らない** |
| `analyze_audio` | 音声ファイル / 音声アイテムのラウドネス・トゥルーピーク・帯域・テンポ・キーを数字で返す。`compare` で参考曲との差 |
| `analyze_track` | 1 つのトラックの帯域と音量 |
| `analyze_masking` | 2 つのトラックで重なっている帯域 |
| `analyze_stereo` | ステレオの広がりと、モノラルにしたときの互換性 |
| `analyze_dynamics` | 音量の変動 |
| `detect_clipping` | ピークがしきい値に達した位置 |

### 参考曲の採譜（採譜版だけ）

| 名前 | 内容 |
|---|---|
| `analyze_song` | 参考曲から小節ごとのコード・構成・メロディとベースの要約。待たない。同じ file でもう一度呼ぶと状態確認。**`[transcribe]` のときだけ出る** |
| `get_part` | 採譜結果から範囲を指定してメロディ / ベース / コードを取る。音符は `write_midi` と同じ形。**`[transcribe]` のときだけ出る** |

### そのほか

| 名前 | 内容 |
|---|---|
| `ping` | 疎通確認とレイテンシ計測 |
| `read_notes` | ユーザーが書いた設定メモ（マークダウン）を読む。説明文には目次だけが載る |
| `check_for_updates` | 新しい版が公開されているかを調べる。ファイルは変えない（更新は `update.bat`） |
| `reaper_eval` | REAPER 内で Lua を実行する脱出ハッチ。**`--allow-eval` のときだけ出る** |
| `reaper://project/state` | プロジェクト状態をツール枠を消費せずに読む |

## トラックの指し方

| | 書き方 | 性質 |
|---|---|---|
| 名前 | `"bass"`（部分一致可） | 人間が言う形。当たらなければ**止まる** |
| GUID | `"{819E9D76-...}"`（返り値の `guid`） | 並べ替え・改名で変わらない。古ければ**止まる** |
| index | `3`（0 始まり） | 位置。トラックを足す / 並べ替えると**ずれる** |

どれも `track` 引数にそのまま渡せる（配列に混ぜてもよい）。
既定は名前で、同名や並べ替えをまたぐ追跡が要るときに GUID を使う。
**index は古くなると黙って別のトラックに当たる**ので、跨いで持ち回さないこと。

## 時間の指定

位置と長さは別物として受ける。秒への変換は REAPER 側で行うので、
テンポや拍子が途中で変わるプロジェクトでもずれない。

| | 書き方 |
|---|---|
| 位置 | `"bar 5"`（5 小節目の頭）/ `"5.1.0"`（小節.拍.tick）/ `"2:30"` / `12.5`（秒） |
| 長さ | `"8 bars"` / `"2 beats"` / `"1/4"`（`"1/8."` 付点、`"1/4t"` 3 連）/ `2.5`（秒） |

**小節も拍も画面表示と同じ 1 始まり**（曲の先頭は `"bar 1"` = `"1.1.0"`）。

```python
# 「5 小節目から 9 小節目をループ再生」= 1 往復
transport(action="play", time_selection=["bar 5", "bar 9"], loop=True)
```

## MIDI の書き方

ノート 1 つは `{"note": "C3", "start": "5.1.0", "len": "1/4", "vel": 96, "chan": 1}`。
`note` 以外は省略でき、**`start` を省くと直前のノートの終端に続く**ので、
メロディは長さだけ書けばよい。`note` に配列を入れると和音、`{"rest": "1/8"}` で休符。

```python
# 「ベースに 8 分のベースラインを 8 小節」= 1 往復・1 undo
write_midi(track="Bass", at="bar 1", length="8 bars",
           notes=[{"note": "E1", "len": "1/8"}, {"note": "E1", "len": "1/8"}, ...])
```

**`C3` = 60 に固定**している（REAPER の表示オフセット設定には追従しない）。
`read_midi` は同じ形で返すので、読んだものをそのまま書き戻せる
（`start` は小節.拍.tick、`len` は秒）。

CC なども同じ配列に入れる。ランプは 2 点だけ書き、間は REAPER の補間に任せる。

```python
write_midi(track="Strings", mode="merge", notes=[
    {"cc": 11, "ramp": [0, 127], "start": "bar 5", "len": "2 bars", "shape": "linear"},
    {"cc": 1, "value": 64, "start": "5.1.0"},
    {"pitchbend": [0, "+2st"], "start": "7.1.0", "len": "1/4"},  # 音源のレンジが ±2 半音のとき
    {"program": 5, "start": "bar 1"}])
edit_midi(track="Strings", select={"cc": 11}, cc_edit={"add": -10})  # set / scale / delete も
```

- これらは書き込みカーソルを動かさない。`start` を省くと次のノートと同じ位置に入る
- `read_midi` では `notes` と別の `cc` に入る。つなげて `write_midi` に渡せば元に戻る
- `replace` が消すのは書いた種類だけ。ノートだけ書き直しても CC は残る

同じ場所に MIDI アイテムが 2 つできると両方鳴って**耳でしか気づけない**ので、
重なる書き込みは既存アイテムの guid を添えて拒否する。
`mode="merge"` で足す、`item=guid` で置き換える、のどちらかを選ぶ。

## FX の値の指定

パラメータは**画面に出ている表示値**で書く。内部では表示値を目標に二分探索して
設定するので、プラグインごとに単位が違っても `"80Hz"` が 80Hz になる。
生の内部値は受け付けない（単位がプラグイン任せで、範囲外は黙ってクランプされる）。

```python
# 「ベースに ReaEQ 入れて 80Hz でハイパス」= 1 往復・1 undo
add_fx(track="Bass", fx="ReaEQ",
       params={"high_pass_5_enabled": True, "freq_high_pass_5": "80Hz"})
```

**挿したての ReaEQ はハイパス帯域が無効**なので、周波数だけ変えても音は変わらない
（呼び出しは成功し、表示値も 80.0 Hz になる。**耳でしか気づけない**）。
帯域は `<帯域>_enabled` という疑似パラメータで有効にできる。勝手には有効化せず、
効いていない設定には返り値に `effective: false` を付ける。

表示値が数値でない・単調でない・空のパラメータは、当てずっぽうで動かさずエラーで止まる
（Waves は 143 個中 130 個が空文字だった）。両端の表示値がエラーに載るので、
`normalized=True` で 0.0〜1.0 を渡し直す。

重いプラグインは 1 個で 1 秒以上かかり、その間 REAPER の画面が止まるので、
挿入は累計 3 秒で打ち切って残りを `skipped` に返す（エラーにはしない）。

## FX・センドのオートメーション

```python
write_automation(track="Synth", envelope={"fx": "ReaEQ", "param": "freq_high_pass_5"},
                 points=[{"at": "bar 31", "value": "200Hz"}, {"at": "bar 33", "value": "20Hz"}])
write_automation(track="Vox", envelope={"send": "Reverb Bus", "param": "volume"},
                 points=[{"at": "bar 40", "value": "-12dB"}, {"at": "bar 41", "value": "0dB"}])
```

FX の値は `set_fx` と同じ表示値で書く。表示値で書けないパラメータは `envelope` に
`"normalized": true` を足して 0.0〜1.0 で書く。

## 目標値に合わせる（`tune`）

```python
tune(track="MASTER", param="volume", between=["-12dB", "+6dB"], target={"lufs_i": -16})
tune(track="Bass", fx="ReaEQ", param="gain_low_shelf", between=["-12dB", "0dB"],
     change={"low": -3}, measure_at="track", bounds=["bar 17", "bar 25"])
```

`between` の中で値を変えて書き出し、測るのを自動で繰り返す（既定で 8 回まで）。書くのは決まった値だけで、
Ctrl+Z 1 回で戻る。届かなければ値を変えず、理由といちばん近かった値を返す。
測る間は 1 回ごとに REAPER の画面が止まるので、`bounds` は短くするとよい。帯域を測るには `[analysis]` が要る。

## 解析（`analyze_audio`）

```python
# 「参考曲と今のミックスを比べて、ラウドネスと帯域のバランスの違いを数字で説明して」= 2 回
render(output="mix/now.wav")                                   # 返り値の file を
analyze_audio(source="mix/now.wav", compare="D:/ref/song.mp3")  # そのまま渡す
```

- `diff` は **source − compare**。帯域（`bands_db`）は全帯域の合計を 0 dB にした比なので、音量差が帯域差に化けない
- テンポは倍と半分を区別できないので、候補を 2 つ（例 70 / 140）返す。キーは上位 3 候補
- 無音やゲート（-70 LUFS）より小さい音のラウドネスは null（REAPER はそこで 0 LUFS 相当の値を返すので、そのまま読まない）
- 読むだけ。ラウドネスを測っている間は REAPER の画面が止まる（5 分の wav で 1〜2 秒）。同じファイルの 2 回目は覚えた結果を返す

## ミックスのチェック

`mix` / `full` では、書き出したステムを読み取る [5 つの解析ツール](MIX-ANALYSIS.md) が使えます（`[analysis]` が必要）。
`analyze_track` で帯域と音量、`analyze_masking` で 2 本の帯域の重なり、`analyze_stereo` でモノ互換性、
`analyze_dynamics` で音量変動、`detect_clipping` でピークの位置を確認できます。
