# 参考曲の採譜

曲のファイルから、小節ごとのコード、曲の構成、メロディとベースを取り出します。
Windows では `install_full.bat` で入ります（ダウンロードを含めて約 5 GB 使います）。手動で入れる方法は [MANUAL-INSTALL.md](MANUAL-INSTALL.md) を見てください。
GPU なら数十秒、CPU だけなら数分かかることがあります。

## 使い方

```python
# 参考曲のサビ（と推定した区間）のコードとメロディを REF に置く
s = analyze_song(file="D:/ref/song.mp3")     # 初回は {id, status: "running"}
# 同じ file でもう一度 → 終わっていれば要約（sections / key / tempo）
p = get_part(id=s["id"], part="melody", bars="17-24")
write_midi(track="REF melody", notes=p["notes"], at=p["notes"][0]["start"])
```

- `[transcribe]` が入っていて、profile が `compose` / `full` のときだけ出る
- 位置は**参考曲の**小節.拍.tick。プロジェクトのテンポが違っても `write_midi` に渡せる
- メロディは主旋律 1 本。和音の内声は出さない
- キャッシュは、`install_full.bat` なら導入フォルダの `cache`、手動なら `%LOCALAPPDATA%/reaper-mcp/transcribe`（`reaper-mcp cache clear` で結果だけ消す）

## 使うモデルとライセンス

モデルは配布物に含まず、各配布元から利用者の PC にダウンロードします。採譜を使わなければダウンロードしません。

| モデル | 用途 | 重みのライセンス | 学習データ |
|---|---|---|---|
| htdemucs（Demucs） | 曲をボーカル・ベース・ドラム・その他に分ける | MIT | MUSDB18-HQ（非商用のデータを含む）と独自の 800 曲 |
| Beat This! `final0` | 拍と小節の頭 | MIT | 16 データセット（ASAP / Filosax / Candombe / RWC など。非商用・研究限定を含む） |
| BTC（ChordMini） | コード | MIT | Isophonics / Billboard / FMA / DALI / MAESTRO（CC BY-NC-SA 4.0）/ RWC Pop（研究限定）など |
| RMVPE（RVC の `rmvpe.pt`） | メロディの音の高さ | MIT | MIR-1K / PTDB / M4Singer と見られるが、この重みについては未確認 |

重みはいずれも MIT だが、**学習データには非商用・研究限定のものが含まれる**。
業務で使う場合は、この点を踏まえて判断すること。`reaper-mcp doctor` でも同じ内容を確認できる。
