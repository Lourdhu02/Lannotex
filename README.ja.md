<div align="center">

<img src="https://raw.githubusercontent.com/Lourdhu02/Lannotex/main/docs/assets/logo.svg" width="88" alt="Lannotex logo">

# Lannotex

**重くならない、外部と通信しない、お金もかからない画像アノテーションツール。**<br>
ボックス・ポリゴン・分類 · どんなサイズの画像でも · 標準でオフライン · MIT ライセンス

[English](README.md) · [简体中文](README.zh-CN.md) · **日本語**

[![PyPI](https://img.shields.io/pypi/v/lannotex?color=37b8a5)](https://pypi.org/project/lannotex/)
[![Python](https://img.shields.io/badge/python-3.11%20%E2%80%93%203.14-3776ab)](https://lourdhu02.github.io/Lannotex/getting-started/installation/)
[![Platforms](https://img.shields.io/badge/Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-supported-555)](https://github.com/Lourdhu02/Lannotex/releases)
[![License: MIT](https://img.shields.io/github/license/Lourdhu02/Lannotex?color=37b8a5)](https://github.com/Lourdhu02/Lannotex/blob/main/LICENSE)

<img src="https://raw.githubusercontent.com/Lourdhu02/Lannotex/main/docs/assets/demo.gif" width="860" alt="Lannotex でボックスとポリゴンを描き、保存して次の画像へ進む様子">

</div>

Lannotex は、コンピュータビジョンモデルの学習用に画像へラベルを付けるデスクトップアプリです。
データセットはお使いのディスク上の SQLite ファイル 1 つにまとめて保存され、学習コードがそのまま
読める形式でエクスポートできます。他のツールが重くなる大きな画像や図形の多い画像でも軽快に動きます。
画面は日本語・简体中文・English に対応し、標準ではシステムの言語に従います。

```bash
uv tool install lannotex && lannotex
```

## Lannotex を選ぶ理由

- **図形の多い画像でも速い。** 編集のコストは触った図形の分だけで、画像全体の量には比例しません。
  図形が 200 個ある画像では、以前はマウスを離すたびに 6 秒止まっていた操作が、今は **0.2 ms** です。
  編集が 16 ms を超えると CI が失敗するようにしています。
- **画像サイズを気にしなくていい。** プレビューを超えて拡大すると、タイルピラミッドを一度だけ作って
  キャッシュします。**9 億画素**の TIFF を **98 ms**、メモリ **196 MB** で開き直せます
  (全体をデコードすると 2.7 GB 必要です)。
- **作業が消えない。** 編集は 250 ms 以内に復元用の下書きへ書き込まれ、保存はトランザクションで行われ、
  元に戻す履歴はクラッシュ後も残ります。自己交差したポリゴンや面積ゼロのボックスは、データセットに
  入る前にはじかれます。
- **クリックするだけで輪郭ができる。** スマートポリゴンは、お使いのコンピューター上で動く Segment Anything
  モデルを使います。物体をクリックすると輪郭が作られ、数回のクリックで調整し、Enter で追加します。
  オプションでインストールでき (`pip install "lannotex[ai]"`)、何もアップロードされません。
- **すべて無料で、プライベート。** すべてのエクスポート形式、デスクトップ版、チームでのレビュー機能が
  MIT ライセンスです。アカウント、テレメトリ、ライセンスキー、有料版はありません。

## インストール

```bash
uv tool install lannotex   # 推奨: 独立した環境にインストール
lannotex
```

`pipx install lannotex` や `python -m pip install lannotex` でもインストールできます。各
[リリース](https://github.com/Lourdhu02/Lannotex/releases)には Windows・macOS・Linux 用のスタンドアロン版が
付いており、Python と Qt を同梱しているので他に何も要りません。Python 3.11–3.14 に対応しています。

## 60 秒で最初のデータセット

1. **プロジェクトを作成**し、パイプラインを選びます: *分類*、*物体検出*、*セグメンテーション*、
   *複合パイプライン*。それぞれ必要なツールだけが表示されます。
2. **フォルダーをインポート**します (`Ctrl+I`)。JPEG、PNG、WebP、TIFF、BMP に対応し、画像はコピーせず
   元の場所を参照します。
3. **ラベルを追加**して描きます: `B` でボックス、`P` でポリゴン (`Enter` で完了)、`V` で選択と編集。
4. `Ctrl+Enter` で**保存して次へ**。自動保存と復元用の下書きは常にバックグラウンドで動いています。
5. 学習コードに合わせた形式で**エクスポート**します。

ショートカットはすべて変更できます。表示言語は「ヘルプ → キーボードと設定」で切り替えられます。

## モデルが求める形式でエクスポート

```bash
lannotex export ./dataset ./out --format "YOLO boxes" --split
```

`yolo train` でそのまま使える `data.yaml` と、ファイル名のハッシュに基づく再現可能な train/val/test
分割が作られます。エクスポートのたびに、スキップした内容とその理由が報告されます。

ほかに **Pascal VOC**、**COCO JSON**、**YOLO segments**、**LabelMe JSON**、**分類 CSV**、可逆な
**ネイティブ JSONL** にエクスポートでき、COCO・YOLO・VOC・LabelMe・ネイティブ JSONL は形式を自動判別して
インポートできます。

## コマンドライン

```bash
lannotex new ./dataset                       # プロジェクトを作成
lannotex analyze ./dataset                   # JSON の健全性レポート
lannotex validate ./dataset --strict         # データセットを検査し、問題があれば終了コード 1 (CI 向け)
lannotex export ./dataset ./out --format "YOLO boxes" --split
```

コマンドラインの出力とエクスポートされるファイルは常に英語なので、スクリプトやデータセットは
言語設定に関係なく同じように動きます。

## プライバシー

ソロのプロジェクトはネットワークに一切アクセスしません。チームモードは、入力したホストにだけ接続します。

## ドキュメントと参加

- [ドキュメント](https://lourdhu02.github.io/Lannotex/) (英語) · [LabelMe からの移行](https://lourdhu02.github.io/Lannotex/migrate-from-labelme/) · [LabelImg からの移行](https://lourdhu02.github.io/Lannotex/migrate-from-labelimg/) · [ロードマップ](https://lourdhu02.github.io/Lannotex/ROADMAP/)
- Issue や Pull Request を歓迎します。日本語訳の改善も大歓迎です: 訳文は
  `src/lannotex/locale/lannotex_ja.ts` にあり、手順は [CONTRIBUTING.md](CONTRIBUTING.md#translations) にあります。
- Lannotex が役に立ったら ⭐ を付けてください。より多くの人に届きます。

MIT ライセンス · [LICENSE](LICENSE)
