---
name: findings-triage
description: Present verified review findings on a standalone HTML page so the user can decide in a single round-trip which findings to post or skip, edit draft comment wording, add free-form notes, and paste back a Base64 decision payload for deterministic verification. Use when review findings are ready on someone else's pull request, when delegating triage of multiple review findings on your own changes to the user, or when the user asks for "指摘の一覧", "指摘を出すか決める", "pending review に置く指摘を選ぶ", or "指摘をページで". Do not use when there are only 0 or 1 findings or for informational reports that require no user decision.
---

# レビュー指摘の判断ページ（findings-triage）

自分のレビュー指摘や複数の reviewer の指摘を裏取りしてまとめたものを、単独の HTML ページとして出し、ユーザーが 1 往復で指摘ごとの判断（出す / 出さない の 2 値トグル）、文面案の編集、コメントを返せるようにします。チャットで指摘を 1 件ずつ説明して聞き直す往復をなくすための Skill です。

この Skill の責任は「検証済みの判断の JSON を呼び出し側へ返す」までです。PR への投稿やコードの修正は呼び出し側（`review` skill など）が行います。Claude Code、Codex、Antigravity、Gemini CLI のどのホストでも同じ手順で動きます（ホスト固有のツールは必須手順に入れません）。

## 必要なツールと参照文書

- Python 3（標準ライブラリのみ）: `scripts/findings_tool.py` が入力 JSON の検証、`snapshot_id` の計算、単独 HTML の生成（`build`）、貼り戻されたメッセージの検証（`verify`）を行います。Windows で `python` が無い環境では `py` を使います。
- 固定テンプレート: `assets/findings-page.html`。HTML や JavaScript を手書きせず、必ず `findings_tool.py build` で生成します。
- 入力 JSON・payload・`verify` の拒否条件の正本: [references/findings-contract.md](references/findings-contract.md) を作成前に読みます。記入例は [assets/sample-findings.json](assets/sample-findings.json) にあります。

## 使う場面・使わない場面

- **使う場面:**
  - 他人の PR のレビューで、裏取りを終えた指摘が 2 件以上まとまり、どれを pending review に置くかをユーザーに決めてもらう時
  - 自分の変更に対する複数のレビュー指摘の仕分け（直す / 見送る）をユーザーに委ねる時
  - ユーザーから「指摘の一覧」「指摘を出すか決める」「pending review に置く指摘を選ぶ」「指摘をページで」と求められた時
- **使わない場面:**
  - 指摘が 0〜1 件の時（チャットでそのまま 1 つ聞けば足りる）
  - ユーザーの判断が要らない報告だけの時

## 手順

### 1. 指摘を集めて `findings.json` を作る

[references/findings-contract.md](references/findings-contract.md) のスキーマに従って `findings.json` を作ります。置き場所はリポジトリの外の一時フォルダ（scratchpad や OS の一時ディレクトリ）にし、リポジトリの中には置きません。

- ページに載せる指摘は、すべて一次資料で裏取りを済ませます。裏取りできなかった指摘は載せず、`unverified` の一覧に、何が確かめられなかったかを書きます。誤検知や決着済みで外した指摘は `excluded` に理由（`reason`）と一緒に入れます（`excluded` と `unverified` はページ末尾に参考として表示され、判断の対象にはなりません）。
- 指摘は、リポジトリにあるファイル（コード、テスト、設定、リポジトリの中の文書）についてだけにします。PR の本文・タイトル、commit メッセージ、merge や deploy の手順・順序についての指摘は出さず、ページにも `excluded` にも載せません。
- `summary` は 1〜2 文、`detail` は任意とし書くなら 3 行以内にします。
- 各指摘に必須の `risk` を書きます。`impact` には「直さなかった場合」に誰に何が起きるかを利用者や運用の言葉で 1〜2 文で書き、`likelihood`（`high` / `medium` / `low` / `unknown`）は根拠が無ければ推測で埋めず `unknown` にします。起きる条件が特定できる時は `condition` に 1 文で添えます。
- すべての指摘に必須の `draft`（文面案）を付けます。本文（`draft.body`）は 3 文以内を目安にし、「何が問題か」「どこか（ファイルと行、または commit）」「何をしてほしいか」だけを書きます。根拠の詳しい説明や再現の手順は、必要なら 1 文とリンクにします。前置き、背景の言い直し、謝辞は書きません。ユーザー名義のレビューとして相手に届くため、プロジェクトの規約が AI の署名（`— Claude`、`--Claude` など）を求めていても、文面案（`draft.body`）と確認用の訳（`draft.translation`）には AI の署名を一切付けません（`build` も末尾の AI 署名を拒否します）。
- 既存スレッドで議論されている論点は `thread` にスレッドの表示名・URL・作者の回答（`author_stance`）を書きます。決着済みの論点は外し、新しい根拠がある時だけ返信案などとして載せます。

### 2. `build` でページを作り、ユーザーに開いてもらう

```text
python <skill>/scripts/findings_tool.py build --findings <temp>/findings.json --out <temp>/findings-triage.html
```

- 入力にスキーマ違反がある時は違反箇所がすべて標準エラー出力に列挙されて exit 1 で止まるため、すべて直してから再実行します。`draft.body` が 400 文字を超える指摘がある時は、拒否はされず（exit 0 のまま）標準エラー出力に `id` ごとに警告が出るため、長すぎる文面は削れないか見直します。
- ホストのプレビュー機能はページの script が動く時だけ使います。
  - **Antigravity:** `scratch/` の下のファイルリンクを出すだけではエディタで HTML ソースが開くため、必ず会話の `<Artifact Directory Path>` 直下（例: `<Artifact Directory Path>/findings-triage-<target>.html`）に Artifact（`ArtifactMetadata`: `UserFacing: true`, `RequestFeedback: false`）として登録してサイドパネルに表示します。具体的には、`write_file`（`ArtifactMetadata` 付き）で出力先ファイルを先に作った上で `findings_tool.py build --out <そのパス>` で上書きし、続けて `#ft-data`（`snapshot_id` の検証対象）に触れない先頭行（`<!doctype html>` → `<!DOCTYPE html>`）を `edit_file`（`ArtifactMetadata` 付き）で更新してサイドパネルへ反映させます。
  - **Claude Code デスクトップほか:** ブラウザ pane はプロジェクトの外の `file://` のページを静的なスナップショットとして出し、script が動かず判断の UI が出ないため使いません。動かない時は、`build` が出力した `absolute`（ファイルの絶対パス）を伝えてユーザー自身のブラウザで開いてもらうか、その一時フォルダを `127.0.0.1` で一時的に配信します（例: `python -m http.server <port> --bind 127.0.0.1`。配信したプロセスは往復の後に必ず止めます）。
- ページを作った後に指摘や文面案を 1 文字でも変えたら、必ず `build` をやり直して新しいページを渡します（`snapshot_id` が変わるため、古いページの payload は `verify` で拒否されます）。

### 3. ユーザーが貼ったメッセージを一時ファイルに保存して `verify` する

ユーザーがページ上で「判断を書き出す」を押して会話に貼り付けたメッセージ全文（最後の行が `findings_decisions_base64: ...`）を、リポジトリ外の一時ファイルに保存して検証します。

```text
python <skill>/scripts/findings_tool.py verify --payload-file <temp>/message.txt --findings <temp>/findings.json
```

- 拒否されたら（exit 1）、出力された `errors` の理由をユーザーに伝え、指摘が変わっていた場合など必要ならページを作り直します。検証に通っていないメッセージを判断として扱いません。

### 4. `verify` の結果を呼び出し側の手順へ返す

`verify` が exit 0 で返した JSON（`counts`、`decisions`、`edited`、`overall_comment`）を呼び出し側の手順へ渡し、次の決まりで扱います。

- **`post`:** すべての指摘に文面案（`draft`）があるため、貼り戻された `draft_body`（未編集または編集後の本文）がユーザーの合意した文面です。元の `placement` と場所（`inline` なら `path` と `line`、`reply` なら `reply_to`、`pr` なら PR 全体）に従って使います。
- **`skip`:** 投稿・対応しません。`comment` が添えられていれば読み、記録や報告に反映し、確認や文面の書き直しを求められていれば対応します（文面を新しく足した・書き換えた指摘でページを作り直す時は、`prior_decision.decision` を `post` にしません）。
- **投稿の形:** ページでの `post` は投稿の許可ですが、実際の投稿形態はプロジェクトや共通の規約に従います（例: PR へは未 submit の pending review として置き、submit 自体はユーザーが行う）。

### 5. 次の往復では `prior_decision` に入れて作り直す

確認や文面改稿の後に同じ一連のレビューで次の往復のページを作る時は、前回検証済みの判断（`post` / `skip`）と経緯メモ（`note`）を各指摘の `prior_decision` に入れて `build` し直します。ただし、文面を新しく足した指摘、または文面を書き換えた指摘は、作り直す時に `prior_decision.decision` を `post` にせず、`{"note": "..."}` のように `decision` を省いて `note` だけに前回の判断を書きます（初期値のトグルがオフになり、新しい文面の確認を飛ばさないため）。
