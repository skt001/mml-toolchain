# MML Toolchain

MIDI、単声MML、コンパクトなASCII譜面文字列を相互変換するコマンドラインツール集です。

[English README](README.md)

## ツール

| ツール | 説明 |
| --- | --- |
| `midi2mml.py` | MIDIファイルをチャンネルごとの単声MMLへ変換します。 |
| `mml2score.py` | 単声MMLをコンパクトなASCII譜面へ変換します。 |
| `score2mml.py` | 譜面文字列を単声MMLへ戻します。 |
| `scoreplay.py` | 譜面文字列を再生、または音声ファイルへ書き出します。 |

各ツールは単独で実行できるPythonスクリプトです。依存関係はスクリプト内に宣言されており、[uv](https://docs.astral.sh/uv/)で実行できます。

## 必要なもの

- Python 3.10以降
- [uv](https://docs.astral.sh/uv/)
- `scoreplay.py`の音声出力用依存関係はuvが自動でインストールします。直接再生には利用可能な音声デバイスが必要です。代わりに`-o`でファイルへ書き出せます。

## クイックスタート

MIDIのチャンネルをMMLへ変換します。

```sh
uv run midi2mml.py song.mid -c 1 > channel1.mml
```

MMLを譜面へ変換し、さらにMMLへ戻します。

```sh
uv run mml2score.py -e 'l8 o4 cdef' -o score.txt
uv run score2mml.py -i score.txt --unit 16 -o converted.mml
```

譜面をWAVファイルへ書き出します。

```sh
uv run scoreplay.py -i score.txt -o output.wav
```

各ツールのオプションは`--help`で確認できます。`--spec mml`または`--spec score`で、そのツールが扱う記法の仕様を表示します。

## 変換時の注意

- MIDIからMMLへの既定変換は、音符の境界から基準単位を選び、タイミングを保持します。`--correct`は、音符を変更または除去する可能性のあるベストエフォートの補正を有効にします。`--inspect`で診断とオプションの候補を確認できます。
- 意味を変える変換が不要な入力では、MMLから譜面への変換は既定の`--unit auto`で音価を正確に保持します。音符の内容が変わる変換が必要な場合、`--lossy`を指定しない限り確認のために停止します。
- 譜面にMMLでは表せない接続がある場合、譜面からMMLへの変換は停止します。`--lossy`を指定すると接続を除去して続行します。
- 譜面の1単位に実時間の長さは定義されていません。再生速度は`scoreplay.py`の`--tick`と`--speed`で調整します。

## 仕様書

- [MML記法](doc/mml_dialect_ja.md) ([English](doc/mml_dialect_en.md))
- [譜面形式](doc/score_format_ja.md) ([English](doc/score_format_en.md))

## ライセンス

MIT Licenseです。[LICENSE](LICENSE)を参照してください。
