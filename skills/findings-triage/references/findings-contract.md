# findings-triage 契約

`findings-triage` が扱う入力 JSON（`findings.json`）、生成ページ、書き出しメッセージの payload、`findings_tool.py` の `build` / `verify` サブコマンドの仕様を定める正本です。

## 1. コマンドと作業ファイル

`findings.json`、生成した HTML、ユーザーが貼り戻したメッセージを保存するテキストファイルは、すべてリポジトリの外の一時フォルダ（scratchpad や OS の一時ディレクトリ）に置きます。リポジトリの中には置きません。

```text
python <skill>/scripts/findings_tool.py build --findings <temp>/findings.json --out <temp>/findings-triage-<short_id>.html [--template <path>]
python <skill>/scripts/findings_tool.py verify --payload-file <temp>/message.txt --findings <temp>/findings.json
```

Windows で `python` が無い環境では `py` を使います。

## 2. 入力 JSON（`findings.json`）のスキーマ

ページに載せる `findings` は、すべて一次資料で裏取りを済ませた指摘だけにします。裏取りできなかった事項は `findings` に載せず、トップレベルの `unverified` に入れます。

```json
{
  "version": 1,
  "title": "ページの見出し",
  "locale": "ja",
  "context": {
    "repository": "owner/name",
    "work_item": {"label": "表示名", "url": "任意"},
    "targets": [{"id": "t1", "label": "#101 列を足す", "url": "任意", "head_sha": "任意"}],
    "reviewers": [{"id": "self", "label": "自分"}, {"id": "rev-a", "label": "Reviewer A"}],
    "generated_at": "ISO 8601"
  },
  "findings": [
    {
      "id": "A1",
      "target": "t1",
      "kind": "bug | decision | test-gap | description | naming | question | other",
      "severity": "blocker | should-fix | minor | info",
      "title": "短い見出し",
      "summary": "1〜2 文",
      "risk": {
        "impact": "直さなかった時に、誰に何が起きるか（1〜2 文）",
        "likelihood": "high | medium | low | unknown",
        "condition": "起きる条件（任意、1 文）"
      },
      "detail": "任意（3 行以内を目安）。プレーンテキスト。空行で段落、'- ' で始まる行は箇条書き、`code` は等幅",
      "evidence": [{"label": "説明", "location": "path:line（任意）", "url": "任意"}],
      "sources": ["self", "rev-a"],
      "thread": {"label": "既存スレッドの表示名", "url": "任意", "author_stance": "作者の回答の要約（任意）"},
      "recommendation": "post | skip | reply | ask",
      "recommendation_reason": "推奨の理由",
      "prior_decision": {"decision": "post | skip", "note": "いつ、どう決めたか"},
      "draft": {"placement": "inline | pr | reply", "path": "inline の時", "line": 1, "reply_to": "reply の時", "body": "投稿する言語の簡潔な文面（3 文以内目安）", "translation": "確認用の訳（任意）"}
    }
  ],
  "excluded": [{"title": "外した指摘", "reason": "理由"}],
  "unverified": ["確かめていないこと"]
}
```

### 必須項目と制約

- 必須項目:
  - トップレベル: `version`（整数の `1`）、`title`（空でない文字列）、`context`、`findings`（1 件以上）
  - `context`: `repository`（空でない文字列）、`targets`（1 件以上、各要素に一意な `id` と `label`）、`reviewers`（1 件以上、各要素に一意な `id` と `label`）
  - `findings[]`: `id`、`target`、`kind`、`severity`、`title`、`summary`、`risk`（`risk.impact` は空でない文字列、`risk.likelihood` は列挙値）、`sources`（1 件以上）、`recommendation`、`draft`
  - 上記以外は任意（`locale` は `"ja"` または `"en"`、省略時は `"ja"`。`detail`、`risk.condition`、`evidence`、`thread`、`recommendation_reason`、`prior_decision`、`draft.translation` は任意）
- 廃止・禁止項目:
  - `findings[].verification` および `findings[].evidence[].verification` は受け付けません（残っている場合、`build` はエラーとして拒否します）
  - `hold` および `undecided` は判断・推奨・`prior_decision` のいずれでも受け付けません
- 識別子と参照整合:
  - `findings[].id` は `^[A-Za-z0-9_-]{1,20}$` に一致し、`findings` の中で一意であること
  - `findings[].target` は `context.targets[].id` に含まれる値であること
  - `findings[].sources[]` の各値は `context.reviewers[].id` に含まれる値であること
- 列挙値:
  - `kind`: `bug` | `decision` | `test-gap` | `description` | `naming` | `question` | `other`。`description` はリポジトリの中の文書（README、docs、用語集など）の誤りを指します（PR の本文・タイトルや commit メッセージは指摘の対象外）
  - `severity`: `blocker` | `should-fix` | `minor` | `info`
  - `risk.likelihood`: `high` | `medium` | `low` | `unknown`
  - `recommendation`: `post` | `skip` | `reply` | `ask`
  - `prior_decision.decision`: `post` | `skip`
  - `draft.placement`: `inline` | `pr` | `reply`
- `prior_decision` の条件:
  - `decision`（`post` | `skip`、任意）と `note`（空でない文字列、任意）のうち少なくとも一方を持つオブジェクト。`decision` を省略して `note` だけを書いた指摘は、前回の経緯を表示しつつトグルの初期値がオフ（`skip`）から始まります（文面案を新規追加または書き換えて作り直す時に使います）。
- `draft` の条件（全指摘で必須）:
  - `draft.body` は空でない文字列
  - `draft.body` および `draft.translation` の末尾に AI の署名（`— Claude`、`--Claude`、`- Claude`、`🤖 ...` など）を付けないこと（ユーザー名義のレビューとして投稿されるため、`build` は AI の署名が付いた入力を exit 1 で拒否します）
  - `draft.placement` が `inline` の時は、`path`（空でない文字列）と `line`（1 以上の整数）が必須
  - `draft.placement` が `reply` の時は、`reply_to`（空でない文字列）が必須
  - **文面長の警告閾値（400 文字）:** `draft.body` が `400` 文字を超える指摘がある場合、`build` は拒否せず（exit 0 のまま）、該当する指摘の `id` ごとに標準エラー出力へ警告（`warning:`）を列挙します。
- `build` は、スキーマ制約に違反する入力について違反箇所をすべて標準エラー出力に列挙し、exit 1 で拒否します。

## 3. `snapshot_id` の計算

`snapshot_id` は、入力 JSON（読み込んだ `findings.json` のオブジェクトそのもの。`risk` や `draft.body` を含む全体）を次の条件で直列化した UTF-8 バイト列の SHA-256 ダイジェストに `"sha256:"` を付けた文字列です。

- オブジェクトのキーを辞書順に並べる（`sort_keys=True`）
- 区切りの空白を入れない（`separators=(",", ":")`）
- 非 ASCII 文字をエスケープせずそのまま UTF-8 にする（`ensure_ascii=False`）

指摘・リスク・文面案を 1 文字でも変えてページを作り直すと別の `snapshot_id` になります。`build` は計算した `snapshot_id` をページに埋め込みます。

## 4. ページの振る舞いとデータ安全性

- ページは外部のリソース（CDN、フォント、画像の URL）を一切読まない単独の HTML で、`file://` で直接開いて動作します。
- `build` は埋め込み JSON の `&`、`<`、`>`、`\u2028`、`\u2029` をエスケープして `<script type="application/json">` に格納します。ページの JavaScript はすべての要素を DOM API（`createElement` と `textContent` / フォームの `.value`）で構築し、`innerHTML` に生の入力を入れません。URL リンクは `http://` または `https://` のみを有効なリンクとして描画します。
- 上部の固定の帯に見出し、出す件数（`出す n / 全体`）、「判断を書き出す」ボタンを置き、コンテキスト欄にリポジトリ、作業項目、対象（`targets`）、reviewer の一覧、生成時刻、`snapshot_id` を表示します。
- 指摘は `target` ごとの見出しの下に、1 件 1 行の一覧（表）で並べます。
  - 一覧の列は次の **5 列だけ**にします:
    1. **トグル（判断）**: 1 つの 2 値トグル（オンで「出す (`post`)」、オフで「出さない (`skip`)」）。初期値は `prior_decision.decision` があればそれ（`post` または `skip`）、無ければ（`prior_decision` なし、または `note` だけの場合も）オフ（`skip`）。
    2. **`id`**
    3. **見出し**: `title`。`prior_decision.decision` が `"post"` の行には、その指摘の詳細を一度開くまで見出しの横に「文面を確認」の小さな印を出します。
    4. **重さ**: `severity` の印。
    5. **リスク**: `risk.likelihood` の印と `risk.impact` の先頭（長い時は省略記号）。
  - 行を押すとその指摘を選択して強調し、詳細を表示します。画面の幅が `1100px` 以上の時は右側の固定のサイドパネル、それより狭い時はその行の直下に開くアコーディオン（`colspan="5"`）に同じ詳細部品を描画します。
  - 一覧の行のトグルをオン（`post`）に切り替えた時は、その指摘の詳細（サイドパネル、狭い画面ではアコーディオン）を自動で開き、文面案の欄までスクロールします。
  - 詳細は上半分と下半分の 2 段に簡素化します:
    - **上半分（1 つのまとまり）:** 見出しで区切った複数の欄にせず、小さなラベル付きの行として次の順に詰めて並べます:
      1. 要約（`summary`）
      2. 対象のコード（`evidence[].location` をリンクの列で表示）
      3. リスク（`risk.likelihood` の印と `risk.impact`、`risk.condition` があれば続けて 1〜2 行で表示）
      4. 推奨と理由（`recommendation` の印と `recommendation_reason` を 1 行で表示）
      5. 根拠（`evidence[].label` と、既存スレッド `thread` および作者の回答 `author_stance`）
      6. 詳細（`detail` がある時だけ、同じまとまりの末尾に表示。空行で段落、`'- '` で始まる行は箇条書き、`` `code` `` は等幅）
    - **下半分:** トグル、前回の判断（`prior_decision` の `note` を 1 行で表示）、文面案（編集欄、編集済み表示・復元ボタン、確認用の訳）、自由記述のコメント欄だけを置きます。
  - `evidence` の `location` リンク規則: `evidence[].url`（`http://` または `https://`）があればその URL にします。`evidence[].url` が無い場合に URL を組み立てるのは、`target.url`（無ければ `context.repository`）が GitHub で、かつ `target.head_sha` がある時だけです（`https://github.com/<owner>/<name>/blob/<head_sha>/<path>#L<line>`）。それ以外は `location` をリンクにせず文字だけ出します。
  - フォーム入力中を除き、上下の矢印キー（または `j` / `k`）および詳細上部の「前へ」「次へ」ボタンで表示中の前後の指摘へ移動できます。
- `target`、`kind`、`severity`、`risk.likelihood`、判断（すべて / 出す / 出さない）で絞り込めます。選択中の指摘は、選択が別の指摘へ移る（または閉じる）まで「判断」の絞り込みから外して表示し続けるため、絞り込み中に行のトグルをオンにした時も詳細が開いて文面案を確認できます。
- `excluded` と `unverified` はページの末尾に一覧で出し、判断の対象にはしません。
- ページ全体へのコメント欄を 1 つ置きます。
- 入力状態はブラウザの `localStorage` に `snapshot_id` をキーにして保存し、同じ `snapshot_id` のページを再読み込みすると復元されます。
- 「判断を書き出す」ボタン（上部固定帯とページ下部の両方）は、人が読む要約（見出し行、`出す (n): ids`、`出さない (m): ids`、`編集した文面 (k): ids`、`コメントあり (j): ids`、`全体コメント: あり | なし`）と、最後の 1 行 `findings_decisions_base64: <payload>` からなるメッセージを生成します。クリップボードへのコピーを試み、失敗したらテキストを選択して `Ctrl+C`（Mac は `⌘C`）を促します。書き出した後に判断・コメント・文面などの状態が変わった時は、書き出し欄とコピーボタンを消して「判断が変わったので、もう一度書き出してください」と表示します。

## 5. payload のスキーマ

`findings_decisions_base64:` の後ろの文字列は、次の UTF-8 JSON を Base64 エンコードしたものです。

```json
{
  "version": 1,
  "kind": "findings-decisions",
  "snapshot_id": "sha256:...",
  "repository": "owner/name",
  "decisions": [
    {
      "id": "A1",
      "decision": "post | skip",
      "comment": "",
      "draft_body": "ページ上の最終の本文",
      "draft_edited": false
    }
  ],
  "overall_comment": ""
}
```

## 6. `verify` の出力と拒否条件

### 成功時（exit 0）

標準出力に次の JSON を出力します。

```json
{
  "status": "ok",
  "snapshot_id": "sha256:...",
  "counts": {"post": 1, "skip": 0},
  "decisions": [
    {
      "id": "A1",
      "decision": "post",
      "comment": "",
      "draft_body": "最終の本文",
      "draft_edited": false,
      "placement": "inline",
      "path": "src/orders/cancel_service.py",
      "line": 58
    }
  ],
  "overall_comment": "",
  "edited": []
}
```

- `decisions` は `findings.json` の順に並びます。
- 各要素には `draft_body`、`draft_edited`、`placement`、および `placement` に応じた場所（`inline` なら `path` と `line`、`reply` なら `reply_to`）を含めます。
- `edited` は `draft_edited` が `true` の指摘の `id` の配列です。

### 拒否条件（exit 1）

次のいずれかに当たる場合は、該当する理由をすべて列挙した JSON（`{"status": "error", "errors": [...]}`）を出力し、標準エラー出力にも理由を列挙して exit 1 で拒否します。

1. `findings_decisions_base64:` の行が無い、または 2 行以上ある
2. Base64 または UTF-8 JSON オブジェクトとして読めない
3. `version` が `1` でない、または `kind` が `"findings-decisions"` でない
4. `snapshot_id` が `findings.json` から計算した値と違う（ページを作った後に指摘が変わった）
5. `repository` が `findings.json` の `context.repository` と違う
6. `decisions` に、`findings.json` に無い `id` がある、同じ `id` が 2 回以上ある、または `findings.json` の `id` が欠けている
7. `decision` が列挙の値（`post` | `skip`）でない、または `comment`（および `overall_comment`）が文字列でない
8. `draft_body` が文字列でない（指定時）、または `decision` が `"post"` なのに `draft_body` が無いか空（空白のみを含む）
9. `draft_edited` が真偽値でない、または `draft_body` と元の `draft.body` の一致関係と `draft_edited` が食い違う（`draft_body` が無いのに `draft_edited` が `true` の場合を含む）
