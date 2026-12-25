[日本語](README.md) | [English](README.en.md)

# verified-research

Web 調査の答えのすべての主張に、原文どおりの引用つき出典を付けさせる AI エージェント用のスキルです。Claude Code・Codex など、`SKILL.md` を読むエージェントで使えます。付属スクリプトが各ページを実際に取得してその文がページ上に載っているかを照合し、判断が絡む問いや情報源が食い違う問いは、別のサブエージェントが先入観なしで読み直します（Cold read）。

検索の仕方自体はモデルに任せ、あなたに届く結果の品質だけを管理します。具体的には、検証可能な出典・二次まとめより一次情報・確認できなかったものを明示する **Unverified（未確認）** セクションを徹底します。

```
[^1]: https://developers.google.com/custom-search/v1/overview "Existing Custom Search JSON API customers have until January 1, 2027 to transition to an alternative solution."
```

## 実例

[評価テスト](eval/) からの抜粋。質問：*日本の大規模コホート研究では、睡眠時間と死亡リスクについて何が示されているか？*（要約）

| スキルなし | スキルあり |
|---|---|
| JACC 研究では **U字型** の関連が見られ、7時間で死亡リスクが最も低く、短時間（4時間以下）と長時間（10時間以上）のどちらでもリスクが上がった。 | 死亡リスクは7時間前後が最も低く、**長時間睡眠は一貫してリスク上昇と関連している**。**短時間睡眠は一貫していない**：JACC では U字型だったが、JPHC コホートでは調整後に短時間睡眠のリスク上昇は見られなかった。アジアのプール解析でも長時間側に寄った J字型となっている。 |
| 出典：健康財団のまとめページ、スペイン語のニュース要約 | 出典：JACC・JPHC の原著論文とプール解析。すべての引用をページ本文と照合し、確認できなかった点は Unverified に明記 |

先入観なしの再読（Cold read）で結果が食い違うコホート研究が見つかり、結論が書き換わりました。

## なぜこのスキルを使うのか

Claude Code と Codex で行った 100 問の評価（[eval](eval/)）では、原文引用を指示しただけでもモデルが引用文を捏造するケースはまれでした。より大きかった差は次の点です。

- スキルなしでは、出典の **11〜16%** が検証スクリプトから開けない（検証できない）ページを指していたのに対し、スキルありではほぼゼロに減りました。
- Codex では、引用元の主張を実際には裏付けていない引用を **約 3 分の 1** 削減できました（2 モデルによるブラインド判定。Claude Code はもともとこの精度が高い結果でした）。
- 判断を要する問いでは、Cold read によって複数の結論が書き換わりました。
- トレードオフは実行時間で、おおよそ **2〜2.5 倍** かかります。

## 導入

**Claude Code**

```
/plugin marketplace add MetamoL/skills
/plugin install verified-research@metamol
```

**Codex・そのほかのエージェント**

```
npx skills add MetamoL/verified-research
```

どのエージェントへ入れるか聞かれます。すべてのプロジェクトで使うときは `-g` を付けてください。

**手で置く場合**：各エージェントのスキルフォルダ（Claude Code は `~/.claude/skills/`、Codex は `~/.agents/skills/`）へ clone します。

```
git clone https://github.com/MetamoL/verified-research ~/.claude/skills/verified-research
```

Python 3 が必要です。以下は任意で、必要になったときにスクリプトが案内します。

- PDF の出典を照合する場合：`pip install pdfminer.six`
- JavaScript で描画されるページを照合する場合：`pip install playwright && playwright install chromium`

自動取得を拒否するサイトは回避せず尊重します。機械可読な別の公式コピー（公式 API・DOI ページ・アーカイブ等）を引用するか、確認できなかった主張として Unverified に記載する方針です。

## 画像にしかない数値（棒グラフなど）

ベンチマークの棒グラフのように、数値が画像の中にしかない場合は、画像つきの脚注で出典を示せます。追加の API や課金は不要です。

```
python -X utf8 verify_quotes.py --images URL                               # ページ内の画像を「URL | alt」で一覧
python -X utf8 verify_quotes.py --download-image IMAGE_URL [--out PATH]    # 画像を保存し、パスを表示

[^2]: https://example.com/article [image: https://example.com/chart.png] "WQHD・最高画質：平均 155.7 fps、1% low 120.9 fps"
```

スクリプトが確かめるのは、その画像が記事に実在することと、実際に画像として取得できることまでです。数値はエージェントが画像を直接見て読み取り、Cold read で別のモデル（または別のパス）が同じ画像を読み直して、読み違いを防ぎます。

## オプション：主張と引用の整合チェック

```
$env:GEMINI_API_KEY = '...'   # またはユーザー環境変数に設定
python -X utf8 verify_quotes.py --check-support [--support-threshold 0.7] answer.md
```

文字列一致の確認後に `--check-support` を付けると、Gemini Decision 2 API が「照合できた引用は、その引用を付けている本文の主張を本当に裏付けているか」を判定します（文脈から切り取られた引用や、引用より踏み込みすぎた主張は低スコアになります）。スコアがしきい値（既定 0.70）を下回ると終了コード 1 で失敗し、本文から参照されていない脚注は `UNREFERENCED` として報告され API には送信されません。画像つきの脚注も送信されません。追加パッケージは不要（API キーのみ）で、既定ではオフです。

これは公開資料向けの高速な二重チェックであり、反証検索や情報源の重み付けを行う Cold read の代わりにはなりません。主張・引用・ページ抜粋が Google に送信され、無料枠では Google 製品の改善に利用される可能性があるため、非公開・機密文書には使わないでください。

ほかのスキルは [MetamoL/skills](https://github.com/MetamoL/skills) にまとめています。

## ライセンス

[MIT](LICENSE)。著作権表示を残せば、自由に使い、改変し、再配布できます。
