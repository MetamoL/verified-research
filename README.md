# verified-research

An agent skill for Claude Code, Codex, and other agents that read `SKILL.md`, for web research you can audit. Every claim in the answer carries a footnote with a sentence copied verbatim from the source, and a script fetches each page and checks that the sentence is really there. Answers that rest on a judgment or on conflicting sources get a second, cold read by a fresh subagent.

It leaves *how* to search to the model. It only governs what reaches you: checkable sources, primary sources over repetition, and an explicit **Unverified** section for whatever could not be checked.

```
[^1]: https://developers.google.com/custom-search/v1/overview "Existing Custom Search JSON API customers have until January 1, 2027 to transition to an alternative solution."
```

## Example

From the [evaluation](eval/), asked in Japanese: *What do large Japanese cohort studies show about sleep duration and mortality?* (translated, trimmed)

| Without the skill | With the skill |
|---|---|
| The JACC study found a **U-shaped** relationship: mortality was lowest at 7 hours, and both short (≤4 h) and long (≥10 h) sleep raised it. | Mortality is lowest around 7 hours, and **long sleep is consistently linked to higher risk**. **Short sleep is not**: JACC found a U-shape, but in the JPHC cohort short sleep showed no higher risk after adjustment. A pooled Asian analysis found a J-shape, weighted to long sleep. |
| Sources: a health foundation's summary page, a Spanish news summary | Sources: the JACC and JPHC papers and the pooled analysis, each quote checked against the page; an Unverified section lists what was not checked |

The cold read found the cohort that disagreed and rewrote the conclusion.

## Why

In a 100-question test with Claude Code and Codex ([eval](eval/)), models asked for verbatim quotes rarely invented one. The bigger gap: without the skill, 11–16% of citations pointed to pages nothing could open, so no one could check them; with it, almost none. For Codex, the skill also cut quotes that do not support their claim by about a third (judged blind by two models); Claude Code was already good at that. Judgment questions get a cold read that rewrote several conclusions. The trade is speed: about 2–2.5× the time.

## Install

**Claude Code**

```
/plugin marketplace add MetamoL/skills
/plugin install verified-research@metamol
```

**Codex and other agents**

```
npx skills add MetamoL/verified-research
```

It asks which agents to install for. Add `-g` to make it available in every project.

**By hand:** clone this repository into your agent's skills folder (`~/.claude/skills/` for Claude Code, `~/.agents/skills/` for Codex).

```
git clone https://github.com/MetamoL/verified-research ~/.claude/skills/verified-research
```

Needs Python 3. Optional, installed when the script asks:

- `pip install pdfminer.six` for PDF sources
- `pip install playwright && playwright install chromium` for pages rendered by JavaScript

Sites that refuse automated readers are respected, not bypassed: the agent is told to cite a machine-readable copy (official API, DOI page, archive) or list the claim as unverified.

## Optional: claim-vs-quote check

```
$env:GEMINI_API_KEY = '...'   # or set it as a user environment variable
python -X utf8 verify_quotes.py --check-support [--support-threshold 0.7] answer.md
```
After the string match, `--check-support` asks the Gemini Decision 2 API whether each verified quote actually supports the sentence in the answer that cites it (a quote lifted out of context, or a claim stretched beyond it, scores low). Scores below the threshold (default 0.70) fail with exit 1; footnotes no body sentence cites are reported as `UNREFERENCED` and never sent. It needs no extra packages, only the key, and it is off by default.

It is a fast second check for public material, not a substitute for the cold read: it judges one quote against one claim and does not weigh sources or search for counter-evidence. The claim, the quote and an excerpt of the page are sent to Google; on the free tier that data may be used to improve Google's products, so do not run it on private or confidential text.

## 日本語

Web 調査の答えのすべての主張に、原文どおりの引用つきの出典を付けさせる AI エージェント用のスキルです。Claude Code・Codex など、`SKILL.md` を読むエージェントで使えます。引用がページに本当に載っているかをスクリプトで照合し、判断が絡むときは別のエージェントに読み直させます。検索の仕方はモデルに任せます。Claude Code と Codex で行った100問の評価結果は [eval](eval/)。導入は上の Install のとおりです。任意で `--check-support` を付けると、Gemini Decision 2 API が「その引用は、引用元の主張を本当に裏付けているか」を判定します（公開資料向けの高速な二重チェックで、反証検索を含む Cold read の代わりにはなりません。主張・引用・ページ抜粋が Google に送られ、無料枠ではデータが改善に使われる可能性があります）。ほかのスキルは [MetamoL/skills](https://github.com/MetamoL/skills) にまとめています。

## License

[MIT](LICENSE). Free to use, modify and redistribute; keep the copyright notice. 自由に使い、改変し、再配布できます（著作権表示を残してください）。
