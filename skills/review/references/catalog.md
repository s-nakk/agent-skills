# 計画に入れられるレビュー skill

計画を作る時は、この一覧と、プロジェクトの設定の `skills`（プロジェクト固有の skill と、いつ使うか）から選ぶ。端末に入っていない skill は選ばない（Skill の一覧で確かめる）。

## 最低限の段に使うもの

| 段の id | skill | 備考 |
|---|---|---|
| `verify` | プロジェクトの設定の `verify`。無ければ `/verify`、それも無ければ lint・build・test と実物の起動 | 振る舞いが変わる変更は実物を動かす |
| `review` | `independent-final-review` | 新しいコンテキストの reviewer。簡単な変更は Gemini Neon High 1 本、複雑な変更は Fable 5.2 と Gemini Carbon High の 2 本（線引きは `finish-change` §2）。再レビューは同じ reviewer に差分だけ |
| `lens` | プロジェクトの設定の `lens` | draft PR ができてから。PR へコメントを投稿する |

## 足せるもの

| skill | 見るもの | いつ選ぶか | 重さ |
|---|---|---|---|
| `test-case-matrix`（計画モード） | 仕様からテストケースの抜け | 実装の前。振る舞いを変える新機能と大きな変更 | 中 |
| `test-case-matrix`（確認モード） | 足したテストが受け入れ条件と分岐を覆っているか | 受け入れ条件が多い、状態の遷移・お金や数量の計算・認可を変えた | 中 |
| `db-schema-diff` | DB スキーマ（テーブル・列・型・NULL 可否・キー・インデックス・外部キー）の変更を図解した ER 図差分ページ | マイグレーション、`DbContext`、`IEntityTypeConfiguration`、永続化エンティティ、`schema.prisma`、Drizzle、SQL DDL など DB スキーマを変え得るファイルに触れた時（自分の変更・他人の PR とも自動で選ぶ） | 小 |
| `blast-radius` | 差分の外で壊れるもの（データの形、実行の順序、同じデータを読む別のコード） | 共有の部品、API・DB の列・ファイルや通信の形式、設定、依存の版を変えた | 中 |
| `thermo-nuclear-code-quality-review` | 抽象化、巨大化、条件分岐の増殖 | 新しいクラス・層・抽象を足した、1 つのファイルやメソッドが大きく膨らんだ、変更が複数の層にまたがる | 中 |
| `why` | 既存の設計や決まりを変える・消す前に、その理由の記録 | 既存の分岐・設定・制約を消した、作業項目の決定と違う実装を見つけた | 小 |
| `/code-review`（無い環境では `independent-final-review` の PR モード） | 差分の正しさ（行ごと、消した振る舞い、呼び出し元） | 独立レビューとは別の目で差分の行を洗いたい時。他人の PR では基本 | 中 |
| `independent-final-review`（セキュリティ重点） | 認証・認可・tenant 境界・秘密情報・入力の検証 | 認証・認可・外部からの入力・秘密情報の扱いを変えた時（`review` 段の `why` にその観点を明記して重点確認する。独立した `security-review` skill が端末にある場合はそれを足してもよい） | 中 |
| `explained-diff-review` | ユーザーが変更を読むための画面 | ユーザーが差分を自分で読むと言った時、報告の後 | 中 |

## 選ばないもの

- 多数のエージェントを並列に使う skill（`arena`、`swarm`、`interrogate` など）は、ユーザーが名前で呼んだ時だけ計画に入れる
- 同じ観点を見る skill を重ねない。正しさは `review` に任せ、見落としがあれば同じ reviewer に続けさせる
