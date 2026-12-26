# MIX のチェック

`[analysis]` を導入し、MCP サーバを再起動します。5 ツールとも読み取り専用で、mix と full で使えます。
FX やフェーダーの結果を含めるには、先に同じ開始位置から同じサンプルレートでステムを書き出します。
mix には render がないため、書き出しも行う場合は full または mix,deliver を選んでください。

```python
analyze_track(source="stems/Bass.wav")
analyze_masking(source_a="stems/Kick.wav", source_b="stems/Bass.wav", range=[30, 60])
analyze_stereo(source="mix.wav")
analyze_dynamics(source="mix.wav")
detect_clipping(source="mix.wav", threshold=0.999, min_run=3)
```

モノまたはステレオの音声を絶対パスかプロジェクト相対パスで指定します。
単一音源の解析ではアイテム GUID も使えます。元ファイルの該当区間を読み、FX、フェード、音量は反映しません。
range は秒で指定し、アイテムではその先頭を基準にします。結果の時刻はファイル先頭からの秒数です。

- analyze_track は 100 ms ごとの左右平均パワーを 7 帯域に分け、平均・最大・最小を dBFS で示します。帯域端は 20、60、250、500、2000、4000、6000、20000 Hz です。dynamics も返します。
- analyze_masking は短い方の末尾まで比較します。同じ約 100 ms に両方が −45 dBFS 以上の帯域を候補にします。threshold_db=30 なら −30 dBFS 以上に絞れます。band_counts は帯域ごとの該当区間数です。実際に聞こえにくくなるかは試聴してください。
- analyze_stereo は左右の相関と、M/S の全パワーに対する Side の割合（width_ratio）、Mid の割合（mono_compatibility）を返します。完全な逆相なら相関 −1、Mid の割合 0 です。分母がゼロの指標は null です。
- analyze_dynamics は左右の最大サンプルピーク、全チャンネルの RMS、両者の差、1 秒ごとの RMS の最大最小差を返します。末尾の端数も含みます。レベルの下限は −120 dBFS です。圧縮の強さを断定する指標ではありません。
- detect_clipping は左右どちらかがしきい値に達した連続区間を数えます。両方同時なら 1 サンプルとして集計します。波形の歪みの確定やトゥルーピークの測定には使えません。トゥルーピークと LUFS は analyze_audio で確認します。

overlap と regions の明細は先頭 100 件までです。truncated が true の時は range を絞って再測定できます。count は全件数です。
