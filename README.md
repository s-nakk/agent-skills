# agent-skills

Claude Code、Codex、Antigravity で使う、開発フロー用の自作 Skill 集。
プロジェクト固有の情報は本文から外し、実例だけを各 Skill の `references/examples.md` に匿名化して残している。

## Skill 一覧

| Skill | 役割 | 主な依存 |
|---|---|---|
| [`independent-final-review`](skills/independent-final-review/SKILL.md) | 実装者から独立した reviewer セッションで、PR や commit 差分を read-only のリスク重み付き敵対的検証にかける。再レビューは同じ reviewer を再開する | Claude Code: Fable 5.2 の subagent と、Antigravity CLI（`agy`）の Gemini（`assets/run-gemini-review.sh`）。Codex: `assets/independent-review.config.toml` の profile。Antigravity: subagent |
| [`github-issue-flow`](skills/github-issue-flow/SKILL.md) | GitHub Issue を起点に、既存 Issue を変更せず worktree 分離・テストケース計画・TDD・検証・独立レビュー・完了報告（指示時は draft PR）まで進める定型フロー | `gh` |
| [`thermo-nuclear-code-quality-review`](skills/thermo-nuclear-code-quality-review/SKILL.md) | 抽象化の質、巨大ファイル化、条件分岐の増殖を極めて厳しく審査する保守性レビュー | なし |
| [`test-case-matrix`](skills/test-case-matrix/SKILL.md) | テストケースを、処理の段階ごとの決定表（縦にケース、横に結果を変える因子とその値、必要なら 2 因子の組み合わせ表）にまとめた HTML を作る。実装の前にケースを策定して独立 reviewer に過不足を確かめさせ、ユーザーと合意してから TDD で進める場面と、PR のテストの網羅性を確かめる場面で使う | Python 3（`scripts/build_matrix.py`） |
| [`review`](skills/review/SKILL.md) | レビューの入口。「レビューして」の一言で、自分の変更か他人の PR かを見分け、作業項目と差分を読んで使うレビュー skill を選び、計画として記録・提示してからそのまま回す。自分の変更は `finish-change` の手順で仕上げ、段ごとに記録を残す。他人の PR は既存のスレッドを先に読み、指摘を pending review の下書きまでまとめる | `finish-change`。記録は別のリポジトリの hook `finish-gate.py`（無ければ記録を飛ばす） |
| [`finish-change`](skills/finish-change/SKILL.md) | 実装が終わった変更を、人が差分を読まなくても判断できる状態まで仕上げる。検証（実物を動かす）、独立レビュー、指摘の裏取りと仕分け、修正、証拠つきの報告を 1 本で進める。どのレビューを回すかは `review` の計画に従う | `independent-final-review`。条件付きで `blast-radius`、`thermo-nuclear-code-quality-review`、`explained-diff-review` |
| [`compact-prep`](skills/compact-prep/SKILL.md) | コンテキスト圧縮の前や、別セッション・別エージェントへの引き継ぎ時に、採用・却下した判断と次の一手を状態ファイルへ退避・復元する | Claude Code の圧縮後自動注入は `assets/compact-state-hook.py`（`references/setup.md`） |
| [`explained-diff-review`](skills/explained-diff-review/SKILL.md) | 実装完了後に、変更を画面 → API → アプリケーション → 永続化の順に並べた説明付きレビュー画面を単独 HTML として生成する（左に入口とグループ一覧、右に説明と差分の 2 ペイン。送信はメッセージのコピー & 貼り付け）。2 列差分、ファイル単位の承認とコメント、差分の行に差し込む行コメント、スナップショット ID による承認の同一性検証を含む。差分にはファイルごとの見出し（概要と「エディタで開く」リンク、`--editor` で URL スキームを選択）と、hunk の該当行の直下に差し込む解説（`hunk_notes`、行アンカー対応）を置ける。対になる削除行と追加行では実際に変わったトークンだけを行内で強調する。承認の単位はファイルで、各ファイルのチェックとグループ単位の一括チェックがあり、payload は `approved_files` を運ぶ。CRUD が絡む変更では「データの流れ」タブに、操作ごとにテーブル → エンティティ → 取得モデル / コマンド → API → 生成クライアント型 → 画面の型 → 画面の各段をフィールド一覧で並べ、段の間をフィールド単位の線（そのまま / 改名 / 型変換 / 計算）で結び、生まれる・止まるフィールドに印を付ける（`data_flows`）。ドキュメント、テスト、生成物（EF の designer など）のファイルは既定で画面から外し、スナップショット ID には含める（`--include-docs-and-tests`、`--include-generated`、`--leave-out` で調整）。グループ内のファイルは呼び出しの順（`reading_order`）に並べられ、グループ一覧にはその流れの起点（`trigger`）を出す。変更が追加・変更した API は、グループの説明の下に Request と Response の項目の表、型の定義、Response の JSON サンプルを出す（`apis`）。変更が複数の入口（定時ジョブ、キュー、API）を通る時は、入口ごとのタブでグループを切り替える（`entries`）。`--target artifact` で、非公開の claude.ai Artifact として公開できる形にもできる。画面の言語は生成時に `locale` で日本語 / 英語を選ぶ | Python 3、`git`。生成した HTML をブラウザで開く（localhost 配信可） |
| [`findings-triage`](skills/findings-triage/SKILL.md) | 裏取り済みのレビュー指摘（全件に文面案つき）を単独 HTML のページ（5 列の一覧と、サイドパネルまたはアコーディオンの詳細）にし、指摘ごとの「出す / 出さない」のトグル・文面案の編集・自由記述のコメントを 1 往復で受け取って検証済みの判断 JSON を呼び出し側へ返す | Python 3（`scripts/findings_tool.py`）。生成した HTML をブラウザで開く |
| [`db-schema-diff`](skills/db-schema-diff/SKILL.md) | マイグレーション・`DbContext`・永続化エンティティ・`schema.prisma`・SQL DDL などの変更から、対象リポジトリに追跡・未追跡ファイルを一切作らずに GitHub Next Projections（`database/v0` 抽出器・`database` 描画器）で色分けされた ER 図差分の単独 HTML と変更サマリー JSON を生成する。`review`（自分の変更・他人の PR）から自動で呼ばれる | Python 3（`scripts/schema_diff_tool.py`）、`projections` CLI、`git`（`--pr` 指定時は `gh`） |

Issue なし・ローカル完了も選べるため、以下のフローは全プロジェクトへの必須条件ではない。

実装の前後をつなぐ組み合わせ: 仕様が固まったら `test-case-matrix` でテストケースを計画（事故につながる変更だけ合意待ち） → 実装 → `review`（「レビューして」）で計画を作り、`finish-change` の手順で検証とレビューを通して報告。`independent-final-review` などのどれを回すかは、`review` が作業項目と差分から計画として決める。

Issue を採用した場合の組み合わせ: `github-issue-flow` で Issue を確定 → 実装 → `review` / `finish-change`（`independent-final-review` 含む） → 指示または repo 規約がある時は draft PR。設計・承認の条件は各 repository の規約に従う。`thermo-nuclear-code-quality-review` は保守性を別軸で見たい時に追加で使う。`explained-diff-review` は実装と独立レビューが終わった変更をユーザーがブラウザで確認・承認する時に使う。

## 導入

### skills CLI（推奨）

Windows / Mac ともに、導入先の端末で直接取得する。Node.js（npm / npx）と Git が必要。

```bash
npx skills add s-nakk/agent-skills
```

Windows PowerShell で `npx.ps1` の実行が制限される場合は、先頭を `npx.cmd` にする。CLI のオプションは [skills の公式 README](https://github.com/vercel-labs/skills) を参照する。

### clone + symlink（macOS / Bash 環境）

Codex は `~/.agents/skills` を、Claude Code は `~/.claude/skills` を、Antigravity は `~/.gemini/config/skills.json` を読む。`scripts/install.sh` は両方への symlink と `skills.json` への登録をまとめて行うので、`git pull` 1 回で全ツールに反映される。

```bash
git clone https://github.com/s-nakk/agent-skills.git ~/projects/agent-skills
~/projects/agent-skills/scripts/install.sh
```

`scripts/install.sh` は `skills/*` を `~/.agents/skills/<name>` と `~/.claude/skills/<name>` へ symlink し、あわせて `~/.gemini/config/skills.json` の `entries` へ `<repo>/skills` を既存エントリを保ったまま追加する。symlink 対象は `AGENT_SKILLS_DIRS`（`:` 区切り）、`skills.json` への登録の省略は `AGENT_SKILLS_SKIP_ANTIGRAVITY=1` で変えられる。既存の実体ディレクトリがある場合はそれを飛ばして報告し、最後に exit 1 を返す。

### Antigravity（Windows / 手動登録）

Windows 環境の Antigravity では junction（ディレクトリリンク）が探索対象から外れる場合があるため、`~/.gemini/config/skills.json` の `entries` へリポジトリ内の `skills` フォルダを絶対パスで登録する（コピー不要で `git pull` に追従する）。

```json
{
  "entries": [
    {
      "path": "C:/projects/agent-skills/skills"
    }
  ]
}
```

### フォルダーコピー（手動導入が必要な場合）

GitHub の「Code → Download ZIP」で取得・展開し、必要な `skills/<名前>` フォルダーをコピーする。コピー方式は `git pull` で自動更新されない。

| ツール | Mac | Windows ネイティブ |
|---|---|---|
| Codex | `~/.agents/skills/` | `%USERPROFILE%\.agents\skills\` |
| Claude Code | `~/.claude/skills/` | `%USERPROFILE%\.claude\skills\` |

### Skill ごとの追加設定

- `independent-final-review`（Gemini）: Antigravity CLI（`agy`）が PATH にあり、ログイン済みであること。`assets/run-gemini-review.sh` が `assets/gemini-review.settings.json`（書き込み系の deny rule）を読むので、追加のコピーは要らない
- `independent-final-review`（Codex）: `skills/independent-final-review/assets/independent-review.config.toml` を `$CODEX_HOME/independent-review.config.toml`（既定 `~/.codex/`）へコピーする。read-only sandbox と GitHub への network だけを許可する profile
- `compact-prep`（Claude Code の自動注入を使う場合）: `skills/compact-prep/references/setup.md` に従って hook を登録する。Antigravity や Codex、ツール間の手動引き継ぎでは hook 登録なしで状態ファイルの保存・読み込みとして使える
- `explained-diff-review`: Python 3 と `git` が PATH にあること。`scripts/review_tool.py` がスナップショット取得、レビューデータの検証、画面生成、返信 payload の検証を行う。画面は `assets/review-page.html` の固定テンプレートから単独 HTML として生成し、作業ファイル（`snapshot.json`、`review.json`、生成した HTML）は repository の外に置く。ブラウザで直接開くか、localhost で配信して表示する。Claude Code で `Artifact` ツールがあり、ユーザーが求めた時は、`--target artifact` で作って非公開の Artifact として公開できる（差分とパスが claude.ai へ送られるので、初回は承諾を取る）
- `db-schema-diff`: Python 3、`git`、GitHub Next Projections CLI（`projections`）が PATH（または `~/bin`）にあること。作業ファイルと生成 HTML はすべて対象リポジトリの外に置かれる。大規模リポジトリで自動探索を省く場合は `~/.claude/review/<リポジトリ名>/config.json` の `schema_diff` に抽出対象を書く

## プロジェクト固有の規約との関係

各 Skill は「repository の agent 規約ファイル（`AGENTS.md`、`CLAUDE.md`）が定める規約を優先する」前提で書いている。Issue の運用、worktree の場所、push の既定、契約 ID の体系はプロジェクト側に書き、Skill 本文には持ち込まない。

## 表記

- Skill 本文と commit message は日本語。技術識別子は原文のまま
- `github-issue-flow` と `thermo-nuclear-code-quality-review` の本文は英語（前者は `gh` の出力や GitHub の用語と対応させるため、後者はレビュー文言をそのまま英語コメントに使えるようにするため）
- `explained-diff-review` の本文と参照文書も英語（両ホストで同じ文書を使うため。画面の言語は生成時に `locale` で選ぶ）

## License

MIT
