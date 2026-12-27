---
name: db-schema-diff
description: >-
  DB スキーマや永続化モデルに関わる変更（EF Core の Migration・DbContext・IEntityTypeConfiguration・Entity、
  Prisma、Drizzle、Rails、Django、SQL DDL など）から、対象リポジトリに追跡・未追跡ファイルを一切作らずに
  GitHub Next Projections（database/v0 抽出器・database 描画器）で色分けされた ER 図差分の単独 HTML（必要なら PNG）と
  変更サマリー JSON を自動生成する。`review` スキル（自分の変更・他人の PR の両方）でスキーマ関連ファイルが差分にある時に
  自動で選ばれるほか、「DB スキーマの差分を図で出して」「ER 図で差分を見たい」「マイグレーションの差分を図解して」と
  言われた時にも使う。
---

# DB スキーマ差分の図解ページ（db-schema-diff）

マイグレーションの自動生成コードやスナップショットの行差分を読む代わりに、変更前後の DB スキーマ（テーブル・列・型・NULL 可否・主キー・インデックス・外部キーと削除動作）を抽出し、追加（緑）・削除（赤）・変更（黄）を色分けしたインタラクティブ ER 図ページ（単独 HTML）として出します。

対象リポジトリの中には追跡ファイルも未追跡ファイルも一切作りません。Claude Code、Codex、Antigravity のどのホストでも同じ手順で動きます。

## 必要なツール

- Python 3（標準ライブラリのみ）: `scripts/schema_diff_tool.py`
- GitHub Next Projections CLI（`projections`、PATH または `~/bin` / `~/.local/bin` / `~/.projections/bin` に配置済みであること）
- 対象プロジェクトが使うランタイム（EF Core の `efcore-schema` なら .NET SDK / .NET 10 ランタイムなど。ファイルだけを読む Prisma・Drizzle・SQL・Rails などは追加ランタイム不要）

## 使う場面・使わない場面

- **使う場面:**
  - `review` スキル（自分の変更、または他人の PR）で、差分にマイグレーション、`DbContext`、`IEntityTypeConfiguration`、永続化エンティティ、`schema.prisma`、Drizzle スキーマ、SQL DDL など DB スキーマを変え得るファイルが含まれる時
  - ユーザーから「DB スキーマの差分を図で見せて」「マイグレーションを図解して」と求められた時
- **使わない場面:**
  - 画面・文言・純粋な業務ロジックだけで永続化やスキーマ定義に一切触れていない変更（誤って呼んでもスクリプトが事前判定で高速スキップします）

## 手順

### 1. リポジトリ外の一時ディレクトリへ出力して実行する

出力先（`--out-dir`）には必ず **対象リポジトリの外の一時フォルダ**（セッションの scratchpad や OS の一時ディレクトリ）を指定します。リポジトリ内のパスを渡すとスクリプトは exit 2 で拒否します。

```bash
# 自分の変更（既定ブランチとの分岐点 〜 HEAD または未コミット変更を比較）
python <skill>/scripts/schema_diff_tool.py run \
  --repo <リポジトリのパス> \
  --out-dir <リポジトリ外の一時フォルダ>

# 他人の PR（現在のチェックアウトを変えずに PR の base と head を比較）
python <skill>/scripts/schema_diff_tool.py run \
  --repo <リポジトリのパス> \
  --pr <PR番号またはURL> \
  --out-dir <リポジトリ外の一時フォルダ>

# 任意の 2 リビジョン間を比較（静止画 PNG も併せて出す場合は --png）
python <skill>/scripts/schema_diff_tool.py run \
  --repo <リポジトリのパス> \
  --base <before_ref> --head <after_ref> \
  --out-dir <リポジトリ外の一時フォルダ> --png
```

Windows で `python` が無い環境では `py` を使います。規約外のパスにあるスキーマ変更で事前ファイル判定を飛ばしたい時だけ `--force` を付けます。

### 2. レポート JSON（`schema-diff-report.json`）を読んで結果を扱う

実行すると `<out-dir>/schema-diff-report.json`（および標準出力）に結果が出ます。`status` に応じて次のように扱います。

- **`"changed"`（スキーマ変更あり）:**
  - `projections` 配列のうち `changed: true` の項目ごとに、`html_path` に単独 HTML（`file://` でサーバー・ネットワーク不要で動くインタラクティブ ER 図ビューア: Diff / Side-by-side / Animated / Swipe 切替つき）が出力されています。
  - ホストに合わせてユーザーへページを提示し、あわせて `summary.tables`（影響テーブル一覧）と `summary.counts`（追加・削除・変更件数）を報告に添えます。
    - **Antigravity:** `scratch/` 配下のリンクだけではエディタで HTML ソースが開くため、必ず会話の `<Artifact Directory Path>` 直下（例: `<Artifact Directory Path>/schema-diff-<id>.html`）へ次の 3 手順で HTML Artifact として登録し、サイドパネルに描画します。
      1. `write_file`（`ArtifactMetadata`: `UserFacing: true`, `RequestFeedback: false`）で `<Artifact Directory Path>/schema-diff-<id>.html` を作成する
      2. 生成された `html_path` のファイルをそのパスへ上書きコピーする
      3. `edit_file`（`ArtifactMetadata`: `UserFacing: true`, `RequestFeedback: false`）で先頭行（`<!doctype html>` → `<!DOCTYPE html>`）を更新してサイドパネルへ反映する
    - **Claude Code / Codex ほか:** 生成された `html_path` の絶対パスを報告に載せ、デスクトップ環境で開ける時は規定ブラウザ（macOS: `open "<html_path>"`、Windows: `cmd /c start "" "<html_path>"`）または Artifact ツールで開きます。
- **`"unchanged"`（ファイルは触ったが DB スキーマ上の差分は 0 件）:**
  - HTML は生成されません。報告に「DB スキーマ確認: モデル上のテーブル・列・制約に変更なし」と 1 行の証拠として書きます。
- **`"skipped"`（対象外）:**
  - `reason` が `no_relevant_files`・`no_changed_files`・`no_database_projections` のいずれかです。ページは作らず、レビュー計画に入っていた場合は「スキーマ変更なし（対象外）」として段を完了させます。

## プロジェクトごとの高速化・明示設定（任意）

設定が無くても `projections explore --list` から `database/v0` 候補を自動検出し、`Mock/` 等のモック除外・複数 `DbContext` の自動分割・EF Core 用ダミー接続文字列の自動補完を行います。

大規模ソリューションで `explore` の探索時間を省きたい場合や、起動プロジェクト・環境変数を固定したい場合は、`~/.claude/review/<リポジトリ名>/config.json` に `schema_diff` を書きます（リポジトリには何も置きません）。

```json
{
  "schema_diff": {
    "env": {
      "ConnectionStrings__DefaultConnection": "Server=localhost;Database=Dummy;TrustServerCertificate=True"
    },
    "projections": [
      {
        "id": "efcore-app-db",
        "title": "EF Core schema (AppDbContext)",
        "extractor": "efcore-schema",
        "renderer": "database",
        "inputs": {
          "project": "src/App.Server/App.Server.csproj",
          "context": "AppDbContext"
        }
      }
    ]
  }
}
```
