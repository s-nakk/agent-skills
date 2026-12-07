---
name: compact-prep
description: >-
  コンテキスト圧縮（/compact・auto compact）の前や、別セッション・別エージェント（Claude Code / Codex / Antigravity）へ作業を引き継ぐ時に、
  セッション状態を状態ファイルへ保存・復元するスキル。採用・却下した設計判断とその理由、進行中タスク、制約、編集中ファイル、
  再開後の自分への申し送りを固定フォーマットで記録し、文脈喪失（却下案の再提案、検証前デプロイ、作業ログと作業指示の混同）を防ぐ。
  ユーザーが /compact を実行しようとしている時、コンテキスト使用率の警告（context-usage-warning）が注入された時、
  「圧縮の準備をして」「状態を保存して」「引き継ぎファイルを作って」「handoff を読んで続きから」と言われた時に必ず使う。
argument-hint: ""
allowed-tools:
  - Read
  - Write
  - Bash
---

# compact-prep — コンテキスト圧縮・引き継ぎ用の状態保存と復元

## 目的

`/compact`（auto compact を含む）や別セッション・別エージェントへの切り替えでは、会話履歴が要約されるか失われる。要約は「過去の作業ログ」としては妥当でも、「意思決定の構造」（どの案を採用し、どの案をなぜ却下したか）と「次に何をすべきか」が脱落しやすい。
このスキルはそれらを固定フォーマットの状態ファイルへ退避し、再開後のセッションが却下済みの案を再提案したり、検証前の変更を検証済みと思い込んだりすることを防ぐ。

## 保存先の決まり

保存先ディレクトリは `COMPACT_STATE_DIR` 環境変数、未設定なら `~/.claude/compact-state`。
現在の Claude Code セッション ID 展開値: `${CLAUDE_SESSION_ID}`

ファイル名は上の展開値と依頼内容で決める。

1. **上の展開値が実値（UUID 等）に展開されており、別ツールへの引き継ぎ指定が無い時**（Claude Code の `/compact` 前）:
   - `<STATE_DIR>/<上の展開値>.md`
   - 圧縮後は登録済みの `assets/compact-state-hook.py`（`references/setup.md`）が自動で読み込み指示を注入する
2. **上の展開値が未展開のプレースホルダーまたは空文字の時**（Antigravity・Codex）、または **別セッション・別エージェントへの引き継ぎ（handoff）を頼まれた時**:
   - `<STATE_DIR>/handoff-<リポジトリ名>-<ブランチ名>.md`（ブランチ名の `/` 等は `-` に置き換える。git リポジトリ外なら `handoff-workspace.md`）
   - 推測のセッション ID は作らない。Claude Code 上で「別ツールへ引き継ぎたい」と言われた場合もこの handoff ファイルを作成する

## 保存の手順（厳守）

### Step 1: 保存先パスの確定と古いファイルの掃除

上で決めたファイル名を確定し、保存先ディレクトリの作成と 7 日超の古い状態ファイルの掃除を行う（Windows は `python`、Mac / Linux は `python3`）。

```sh
python -c "import os, pathlib, time; d = pathlib.Path(os.environ.get('COMPACT_STATE_DIR', '~/.claude/compact-state')).expanduser(); d.mkdir(parents=True, exist_ok=True); cutoff = time.time() - 7 * 86400; [p.unlink() for p in d.iterdir() if p.is_file() and p.stat().st_mtime < cutoff]"
```

### Step 2: 状態ファイルの作成

確定したパスへ、**以下の見出しをすべて・この順序で**含む Markdown を書き込む。該当がないセクションは見出しごと削除するのではなく `(none)` と書く（見出しの欠落 = 記入漏れとして検出できるようにするため）。

```markdown
# Session State (compact-prep)

- Saved At: <ISO 8601 のローカル時刻>
- Working Directory: <現在の作業ディレクトリ>
- Branch: <現在の git ブランチ。リポジトリ外なら (none)>

## Active Plan

<計画ファイルや仕様書のパスと、その中で現在どこにいるか。なければ (none)>

## Current Phase

<今どの段階か。例: 「再現テスト作成済み・Red 確認済み、最小実装の途中」>

## Task List

<進行中・未着手のタスクの要約。タスク管理ツール使用中ならその ID も>

## Session Decisions

<このセッションで確定した意思決定。最重要セクション。形式:>
- 採用: <採用した方針> — 理由: <理由>
- 却下: <却下した方針> — 理由: <却下した理由>

## Constraints / Blockers

<このセッションで判明した制約・ブロッカー・ユーザーからの明示指示（例: push 禁止、〇〇は変更不可）>

## Parallel Work

<進行中の subagent・バックグラウンドタスク・別セッションとの分担があれば。なければ (none)>

## Editing Files

<未コミット・未検証の変更があるファイルと、その検証状態。「テスト未実行」「lint 未確認」等を明記>

## Recovery Notes

<再開後の自分への申し送り。「次にやること」を具体的な 1 手目から書く。
 例: 「tests/Foo.test.ts:120 のテストが Red のまま。原因は △△ と特定済みで、次は □□ を修正する」>
```

記入時のルール:

- 会話で実際に確定した事実だけを書く。推測・願望を書かない
- 却下案には必ず却下理由を付ける（理由のない却下は再開後に再提案される）
- 固有名詞・ファイルパス・行番号・Issue/PR 番号は省略せず具体的に書く

### Step 3: 記入漏れの検証

書き込んだファイルに固定見出しがすべて存在することを確認する（`<保存先パス>` を置き換えて実行。Windows は `python`、Mac / Linux は `python3`）。

```sh
python -c "import pathlib, sys; txt = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'); req = ['## Active Plan', '## Current Phase', '## Task List', '## Session Decisions', '## Constraints / Blockers', '## Parallel Work', '## Editing Files', '## Recovery Notes']; missing = [h for h in req if h not in txt]; print('\n'.join('MISSING: ' + h for h in missing)); sys.exit(1 if missing else 0)" "<保存先パス>"
```

`MISSING:` が 1 件でも出たら Step 2 に戻って追記する。

### Step 4: 完了報告

ユーザーへ次を報告して終了する（**このスキルは `/compact` 自体を実行しない**）。

1. 状態ファイルの保存先パス
2. 次の案内:
   - Claude Code（hook 登録済み）の `/compact` 前: 「準備ができたので `/compact` を実行してください」
   - Antigravity / Codex の `/compact` 前、または別セッション・別エージェントへの引き継ぎ時: 再開後にそのまま貼れる 1 行（`` `<保存先パス>` を読んで続きから進めて ``）を添える

## 状態ファイルから再開する時（復元手順）

hook の注入、またはユーザーから状態ファイル（handoff ファイルを含む）のパスを指定された時は、作業を始める前に次を行う。

1. 指定された状態ファイルを全文読む
2. `## Session Decisions` の採用案・却下案と理由を正として扱い、却下済みの案を再提案・再実装しない
3. `## Editing Files` と実際の `git status`・`git diff` を突き合わせ、未検証・未コミットの変更を検証済みと思い込まない
4. 圧縮された要約は「過去の作業ログ」として扱い、次の行動は `## Recovery Notes` の 1 手目から始める
