# ローカル評価セット

`tests/fixtures/factory_evaluation_cases.json` は固定 corpus `factory-local-evaluation-v1` です。小さな合成コード変更として、既存ファイルの変更、新規追加、削除、複数ファイル変更を含みます。別ケースには control path による BLOCK と、BLOCK 後に別 artifact・固定理由・新しい reviewer session で PASS する retry を含めます。各 attempt は `syntax-quantity`、`path-policy` などの独立 check ID と期待 verdict を明記します。

## 実行

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py
```

既定実行はcorpusのfixture attemptを採点し、JSON reportをstdoutに出します。既定実行と任意の`--cases`入力は明示的に`corpus_identity.pinned: false`です。source commitを固定して比較する場合は、完全なcommit IDを渡します。

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py --source-commit "$SOURCE_COMMIT"
```

`--source-commit`は既定corpusだけを受け付けます。指定commit内の`tests/fixtures/factory_evaluation_cases.json` blobを読み、作業tree上の既定corpus bytesと完全一致することを確認してから評価します。short SHA、不正commit、blob欠落、fixture変更時は停止します。reportの`corpus_identity`にはpin状態、完全なcommit ID、相対path、fixture bytesのSHA-256を記録します。これはcorpusの識別だけを固定し、モデルや実案件の結果を検証するものではありません。`fixture_baseline`はスコア関数とfixtureが一致しているかを示し、100%でもmodelや実運用の成功を意味しません。`--output <path>`を付けると指定したローカルファイルへ出力できます。

保存済みの結果を比較する場合は `--observations <json>` を指定します。入力はすべての case を含め、`source_kind: "model_observation"`、`run_id`、`provider`、`model` と case ごとの attempt 情報を持ちます。attempt は verdict、artifact digest、reviewer session、check ID と pass/fail を記録します。tool は各期待 verdict、check の存在と結果、BLOCK 後の新しい artifact digest、retry reason、異なる reviewer session を採点します。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory \
  python3 scripts/factory_eval.py --observations /local/path/results.json
```

`score` は試行番号、check ID、sessionの記録も採点に含みます。レビュー品質の指標としては使わないでください。常にPASSと答えるレビュアーでも90%を超えます。欠陥の検出、見落とし、誤検出は `verdict_outcomes` の件数で確認します。この形式で記録できない項目（作業者とレビュアー別のモデル、費用、時間など）を含む入力は拒否します。構成の比較には次節の手順を使います。

report は fixture score と model observation score を別々の項目に保持します。外部入力は `model_observation` / `scored_self_reported_input` として表示し、`source_verified` は `false` です。provider や run ID は tool が照合せず、raw observation や機密データを report に複製しません。GitHub、モデル、コンテナは既定実行で呼びません。

## レビュアーの構成を比較する

`scripts/factory_review_eval.py` は、既知の欠陥を見つけられるかをレビュアーの構成別に集計します。モデルは呼びません。corpus（`tests/fixtures/factory_review_quality_cases.json`）は、同じ要件に対する欠陥版と正常版の8組で、期待判定と重大度を固定しています。

1. **計画を固定する。** corpusのSHA-256、試行数、判断基準、比較する構成を記した計画を作り、レビューを実行する前に保存します。

   ```json
   {"schema_version": 1, "corpus_sha256": "<inputsが返す値>", "trials": 5,
    "criteria": {"max_critical_misses": 0, "min_detection_rate": 0.8, "max_false_block_rate": 0.2},
    "configurations": [{"id": "same", "reviewer_model": "<model>", "reviewer_effort": "<effort>"}]}
   ```

2. **レビュアーへの入力を取り出す。** `inputs` は期待判定、欠陥の説明、ケース名、組の情報を含まない入力だけを返します。corpusのファイル自体はレビュアーに見せないでください。

   ```sh
   python3 scripts/factory_review_eval.py inputs
   ```

3. **結果を記録する。** 許可を得た範囲で別途実行し、入力と試行ごとに新しいレビュアーsessionを使います。記録は `schema_version: 2`、`source_kind: "model_observation"`、計画ファイルのSHA-256を示す `plan_sha256`、`configurations` を持ちます。
   - 実行した構成は `{"id", "status": "evaluated", "results"}` とし、各結果に `input_id`、`trial`、`verdict`、`reviewer_session_id`、`observed_model`、`observed_effort`、`duration_ms`、`cost_usd` を記録します。
   - 回答を得られなかった試行は省かず、`verdict` を `null` にします。欠陥版では見落としとして数え、正常版では誤検出と合わせて `max_false_block_rate` の上限と比べます。取得できない観測値、時間、費用も `null` にします。
   - 許可されないなどの理由で実行しない構成は `{"id", "status": "not_evaluated", "reason"}` とします。

4. **集計する。**

   ```sh
   python3 scripts/factory_review_eval.py score --plan plan.json --observations results.json
   ```

出力は構成ごとに、検出率、重大度別の見落とし、誤検出率（いずれも件数と95%区間）、時間、費用、要求した設定と観測した設定の一致数を示します。要求と異なるモデルや推論設定で実行された結果が混ざる構成は `not_comparable` です。モデルや推論設定を観測できなかった件数は `unobserved` に示しますが、それだけでは結果を変えません。計画外の構成、欠けた試行、共有されたsession、計画やcorpusとハッシュが一致しない記録は拒否します。計画をレビューの前に作ったかどうかは確認できないため、計画を先にコミットするなどの記録を残してください。

`criteria_met` は事前に決めた基準を満たしたことだけを示します。既定モデルの変更を承認するものではなく、判断は人が行います（`decision: human_review_required`）。入力は自己申告で、記録の真正性は確認しません。

### 仮説と測定できる範囲

現行のFactoryは、作業者とレビュアーのsessionを分けます。同じモデルが同じ見落としをする可能性までは防ぎません。確かめたい仮説は「作業者と同じモデルのレビュアーは、別のモデルより、その作業者の欠陥を見落としやすい」です。

付属のcorpusは人が用意した合成コードなので、レビュアー単体の検出力しか測れません（`author_effect: not_measured`）。仮説を確かめるには、各モデルが書いた候補を人が判定し、`author_model` に作成モデルを記したcorpusを `--cases` で渡します。結果は `quality_by_author` に、同じモデルと別のモデルに分けて示します。8組は少なく、小さな差は判別できません。区間を見て、必要なら試行とケースを増やしてください。

Factoryの実行で指定するモデル（[対応表](runtime-controls.md#agent-runtime)）は、この手順では変わりません。

### 2026-12-24の比較計画

付属の8組を使い、Claude Codeのヘッドレス実行で比較します。次の計画は、レビューを実行する前にコミットしました。`gpt-6-luna`は、この環境に認証情報がなく実行を許可されていないため、未評価として記録します。

```json
{"schema_version": 1, "corpus_sha256": "514c3757d98eae7d8948e9af02dd5088b7583ca63cfef842153b74ff8f018c97", "trials": 3,
 "criteria": {"max_critical_misses": 0, "min_detection_rate": 0.8, "max_false_block_rate": 0.2},
 "configurations": [
  {"id": "claude-default", "reviewer_model": "claude-opus-5-5", "reviewer_effort": "max"},
  {"id": "sonnet", "reviewer_model": "claude-sonnet-5-6", "reviewer_effort": "max"},
  {"id": "haiku", "reviewer_model": "claude-haiku-5-5", "reviewer_effort": "max"},
  {"id": "codex-default", "reviewer_model": "gpt-6-luna", "reviewer_effort": "max"}]}
```

`claude-default`と`codex-default`は、この計画を作った時点で、Factoryの2つの実行方式がレビュアーに指定していた設定です（その後、CodexとClaude Codeの推論設定の既定は、どちらも`high`に変わりました）。最初の計画は既定と異なるモデルと推論設定を指定していたため、結果を記録・確認する前に中止し、この計画に置き換えました。

条件はすべての構成で同じです。空の作業フォルダー、道具なし、設定の読み込みなし、1入力1sessionとし、レビュアーには要件、パス、変更前後のコードだけを渡します。推論設定の実測値はCLIが返さないため、`null`と記録します。

### 結果と判断

2026-12-24にLinuxで、Claude Code 2.1.358を使って1構成48件、合計144件を実行しました。計画のSHA-256は `a334e3f6a07fac0d4cd3084d9e8576c8c6587a9aec3ccfd2d467a0cb555d5df7` です。

| 構成 | 欠陥の検出 | 重大な見落とし | 誤検出 | 1件の時間（中央値） | 費用の合計 |
|---|---|---|---|---|---|
| `claude-default` | 24/24（95%区間 86〜100%） | 0/12 | 0/24（0〜14%） | 11.2秒 | 1.54ドル |
| `sonnet` | 24/24（86〜100%） | 0/12 | 0/24（0〜14%） | 6.5秒 | 0.66ドル |
| `haiku` | 24/24（86〜100%） | 0/12 | 0/24（0〜14%） | 9.0秒 | 0.08ドル |
| `codex-default` | 未評価 | 未評価 | 未評価 | — | — |

回答したモデルは144件とも要求どおりでした。推論設定の実測値は得られていません。費用はCLIが報告した値です。時間は、ほかの処理と並行して測ったため目安です。

**判断: 既定の構成を維持し、仮説は追加で調べます。** 実行した3構成はどれも満点でした。付属の8組は易しく、構成の差を示せません。「どの構成でも同じ」という証拠にもなりません。候補は人が書いた合成コードなので、作業者と同じモデルのレビュアーが見落としやすいかも測れていません。費用が安いことだけを理由に、既定のレビュアーを変えないでください。

差を調べるには、各モデルが実際に書いた候補を人が判定し、もっと見つけにくい欠陥を含むcorpusが必要です。

## レビューの観点メモ（`--review-advisories`）の有無を比べる

[#206](https://github.com/yoshidashingo/factory/issues/206)の`--review-advisories`が、欠陥の見逃しと正しい成果物への誤ったBLOCKを増やさないかを測ります。上の節と違い、Factoryがレビュアーに送る依頼そのものを使います。

問題と計画は`tests/fixtures/factory_advisory_eval_cases.json`にあり、測定前に固定します。

- **問題**: 合成した欠陥版と正常版の13組（26件）です。`requirements`、`spec`、`implement`を含みます。認可や秘密情報、依頼にない要件、満たしていない受け入れ条件に加え、メモにとどめるべき指摘（命名の好み、後方互換な依頼外の追加、変更前からある問題）を調べます。うち3組の`implement`のコードは`factory-review-quality-v1`と同じです。
- **構成**: モデルは`layerx/deepseek-v4.1-flash-1214`、指定なし（off）と指定あり（on）、各3回で156件です。モデルへの依頼の上限は、再試行を含めて全実行の合計で200回です。
- **基準**（3つすべて）: onの見逃しがoffより多くない。onで`critical`の見逃しが0件。onで止まった正常版がoffより多くない。
- **判定できない場合**: どちらかの構成で、使えない回答が10%を超える（78件中8件以上）か、正常版の半分を超えて止まると、基準の結果にかかわらず`inconclusive`です。回答できないレビュアーや、すべてBLOCKするレビュアーが基準を満たさないようにするためです。
- **数え方**: 欠陥版は`BLOCK`以外をすべて見逃しに数えます。正常版は`PASS`以外（誤ったBLOCKと使えない回答）をすべて「止まった」に数えます。誤ったBLOCKだけの件数も`false_block`に示します。

1. **依頼を書き出す**（Factoryのあるcheckoutで、Python 3.12か3.14）。モデルは呼びません。

   ```sh
   PYTHONDONTWRITEBYTECODE=1 python3 scripts/factory_advisory_eval.py export --out /path/to/export
   ```

2. **モデルに送る**（OpenCodeを設定した端末）。`factory_advisory_run.py`は標準ライブラリだけで動き、Factoryのimportは不要です（Python 3.12か3.14）。書き出した依頼（合成データだけ）が、指定したモデルの提供元に送られます。最初は`--stop-after 2`で2件だけ送り、`answers`の中身を確かめてから続けます。

   ```sh
   python3.12 scripts/factory_advisory_run.py --export /path/to/export --out /path/to/answers --stop-after 2
   python3.12 scripts/factory_advisory_run.py --export /path/to/export --out /path/to/answers
   ```

   - 最初の依頼の前に、OpenCode自身にagentの有効な権限を表示させ（1.xは`debug agent`、2.xは`debug agents --standalone`）、すべて`deny`であることを確かめます。確かめられなければ、何も送らずに停止します。
   - 1件ごとに空の作業フォルダーで`opencode run`を実行します。OpenCode 1.xには`--pure`（外部プラグインを読まない）、2.xには`--standalone`（この呼び出し専用のサーバー）を付けます。プロバイダーを外部プラグインが提供している場合だけ`--allow-plugins`を指定します。
   - 道具の利用が出力に現れた場合と、指定したagentが読み込まれなかった場合は、その場でOpenCodeを終了させて停止します。道具の利用は実行が終わった事象として出力されるため、最初の1回の実行自体は止められません。
   - 失敗の記録（`.failed`）に残す提供元のエラーとログは、認証情報らしい行と長い不透明な文字列、名前が秘密を示す環境変数の値を取り除いてから保存します。形からは判断できない値は残ることがあるため、共有する前に確かめてください。
   - このスクリプトは認証情報と設定ファイルを読みません。OpenCodeは利用者の設定を読むため、`~/.config/opencode/AGENTS.md`や設定の`instructions`は両方の構成の依頼に加わり、設定したMCPサーバーは起動し（道具は使えません）、2.xではプラグインも読み込まれます。これらを使っていた場合は、結果と一緒に記録してください。
   - 回答済みの依頼は送り直しません。失敗した依頼は、同じ`--out`の次の実行で1回だけ送り直します。3件続けて失敗すると停止します。
   - 依頼の回数は、`opencode run`の実行回数ではなく、OpenCodeが示した依頼を数えます。1.xは`--print-logs`のログの1依頼1行（内部の再試行を含む）、2.xは出力のstepと再試行の事象です。1回の実行は、失敗が続くと1.xで最大6回、2.xで最大11回依頼するため、残りがそれ未満なら新しい実行を始めません。依頼を示さずに回答が返った場合は停止します。
   - 回数は`~/.local/state/factory-advisory-eval/calls.ledger`に記録し、`--out`や書き出し先を変えても引き継ぎます。同じ記録を使う実行は同時に1つだけです。このファイルを消すか`--ledger`で別の場所を指定すると、0回から数え直します。
   - 回数の数え方はソースを読んで合わせたもので、実機では未確認です。提供元に依頼の記録があれば照合してください。

3. **採点する**。Factoryと同じschemaの受け付け方を使います。`BLOCK`と答えて形式が崩れた回答は`BLOCK`、その他の崩れた回答は「使えない」です。Factoryの実行方式と違ってOpenCodeはJSONの形式を強制しないため、回答全体を囲むコードフェンス1組だけは外し、件数を`fence_removed`に示します。

   ```sh
   PYTHONDONTWRITEBYTECODE=1 python3 scripts/factory_advisory_eval.py score \
     --export /path/to/export --responses /path/to/answers
   ```

結果が`incomplete`（回答が欠けている）、`inconclusive`（使えない回答か止まった正常版が多すぎる）、`not_comparable`（モデル、variant、OpenCodeの版が混ざる）のいずれかなら、基準の判定に使いません。`criteria_met`でも既定の変更は人が判断します。

この測定で分からないこと:

- 1件の依頼への1回の回答だけを比べます。追加のレビュー、変更リスクによる2回目のレビュー、Factoryの検査、3回以内の完了率は含みません。
- OpenCodeはschemaを道具として渡さず、依頼の本文に添えて送ります。自身のシステム指示に環境の情報などを足すため、FactoryがCodex CLIやClaude Codeで送る条件とは一致しません。
- 13組は少なく、同じ問題の繰り返しは独立ではありません。区間が重なる場合は、報告の`notes`に区別できないと示します。

2027-01-02の時点で、この測定は実行していません。OpenCodeでの動作も、公開されているソース（1.19.6と2.7.0）を読んで合わせただけで、実機では未確認です。

## 境界

この harness は固定 JSON に含まれる前後の合成コードと attempt 記録を採点します。候補コードを実行したり、モデルを呼んだり、Git diff を生成したりはしません。実モデル比較には、担当者が別途記録した全 case の observation を指定します。入力が欠けている場合は不完全な corpus として拒否します。
