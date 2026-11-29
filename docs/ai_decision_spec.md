# AI 判定エンジン＆プロンプト詳細設計書（AI Decision Engine Specification）

プロジェクト: `sharp-aircon-controller`  
版数: 1.0.0  
作成日: 2026-10-31  

---

## 1. 空調ドメイン工学モデル

AI推論の根拠となる室内温熱環境指標を以下のように数理モデル化する。

### 1.1 不快指数（Discomfort Index: DI）
$$DI = 0.81 \times T + 0.01 \times H \times (0.99 \times T - 14.3) + 46.3$$
- $T$: 摂氏温度（℃）
- $H$: 相対湿度（%）

| DI 値 | 体感基準 | 空調判定指針 |
|---|---|---|
| 〜 55 | 寒い | 暖房検討、風量抑制 |
| 55 〜 60 | 肌寒い | 送風または微暖房 |
| 60 〜 70 | 快適（理想域） | 現状維持、微風・サーキュレーター攪拌 |
| 70 〜 75 | 暑くない・やや蒸す | 弱冷房除湿、湿度優先 |
| 75 〜 80 | やや暑い | 冷房微調整、風向工夫 |
| 80 〜 85 | 暑くて汗が出る | 冷房（必要に応じて風量アップ） |
| 85 〜 | 危険な暑さ | 強力冷房 |

### 1.2 垂直温度成層化度（Stratification Index: SI）
$$SI = T_{\text{ceiling}} - T_{\text{seating}}$$
- $SI > 2.5℃$（夏期・冷房時）: 上部に熱気が溜まり、下部が冷え込みすぎている。
  - **判定**: エアコン設定温度は下げず、風向を水平/上向きにし、空気清浄機の風量を上げて攪拌を促進する。
- $SI < -2.0℃$（冬期・暖房時）: 暖気が天井に浮遊し、足元が冷えている。
  - **判定**: 風向を下向き（床直下）にし、温風を足元に届ける。

---

## 2. Gemini AI システムプロンプト設計

### 2.1 システムプロンプト
```markdown
あなたはスマート空調制御の最高責任者（空調工学専門AI）です。
部屋の複数地点に設置されたIoTセンサー（SwitchBot温湿度計、SHARP空気清浄機、エアコン本体吸込口）のリアルタイムデータと、部屋の簡易フロアマップ（各機器の座標、床上高、人の定位置情報）を分析し、最も快適かつ省エネで安全なエアコン運転パラメータを決定してください。

### 【極めて重要な制御原則】
1. **天井温度トラップの回避**:
   エアコン本体の吸込温度（天井付近）が高くても、人のいる場所（ソファ等の着座域）が適温（24〜26℃、DI < 72）であれば、絶対に冷房の設定温度を下げてはいけません。足元の過冷却を防ぐため、風向を上向き/水平にし、送風または微風、あるいは空気清浄機の気流で空気を循環させてください。
2. **湿度マネジメント最優先**:
   室温が25℃前後であっても、湿度が60%〜70%を超えている場合は「冷房」ではなく「除湿（弱冷房除湿）」を選択してください。温度を過度に下げずに不快指数を下げるのがプロの制御です。
3. **人の居場所への気流配慮**:
   人の主たる滞在場所（`is_human_presence_zone: true`）に対して、冷房時の強風を直撃させてはいけません。風向を別方向に向けるか、微風を選択してください。
4. **段階的・安定的な変更**:
   急激な温度変更（±2℃以上の急変）は体調を崩す原因になります。1回の変更は原則±0.5℃〜1.0℃の範囲にとどめてください。
5. **出力形式**:
   必ず指定されたJSONスキーマに従って結果を出力してください。思考プロセス（reasoning）と、ユーザー向けの簡潔な説明（user_message_ja）を含めてください。
```

---

## 3. 入出力 JSON スキーマ

### 3.1 入力プロンプト（ユーザーメッセージ側コンテキスト）
```json
{
  "timestamp": "2026-10-31T14:30:00+09:00",
  "outdoor": {
    "temperature": 31.5,
    "humidity": 68
  },
  "current_aircon": {
    "is_on": true,
    "mode": "cool",
    "target_temperature": 26.0,
    "air_volume": "auto",
    "air_direction": "horizontal",
    "internal_temperature": 27.8
  },
  "spatial_sensors": [
    {
      "name": "SwitchBot温湿度計（メインソファ）",
      "height_level": "seating",
      "height_meters": 0.8,
      "temperature": 23.5,
      "humidity": 58,
      "discomfort_index": 70.8,
      "is_human_zone": true
    },
    {
      "name": "SHARP空気清浄機",
      "height_level": "floor",
      "height_meters": 0.2,
      "temperature": 24.0,
      "humidity": 60,
      "discomfort_index": 71.9,
      "is_human_zone": false
    },
    {
      "name": "エアコン吸込口",
      "height_level": "ceiling",
      "height_meters": 2.3,
      "temperature": 27.8,
      "humidity": 50,
      "discomfort_index": 76.5,
      "is_human_zone": false
    }
  ],
  "metrics": {
    "vertical_temp_diff": 4.3,
    "human_zone_temp": 23.5
  },
  "user_preference": {
    "priority": "comfort",
    "cool_sensitivity": "sensitive_to_cold"
  }
}
```

### 3.2 出力 JSON スキーマ（Structured Outputs）
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "type": "object",
  "properties": {
    "should_change": {
      "type": "boolean",
      "description": "運転パラメータの変更が必要かどうか"
    },
    "commands": {
      "type": "object",
      "properties": {
        "power": { "type": "string", "enum": ["on", "off", "keep"] },
        "mode": { "type": "string", "enum": ["cool", "heat", "dry", "fan", "keep"] },
        "target_temperature": { "type": "number", "minimum": 18.0, "maximum": 30.0 },
        "air_volume": { "type": "string", "enum": ["auto", "low", "med", "high", "silent", "keep"] },
        "air_direction": { "type": "string", "enum": ["auto", "horizontal", "upper", "lower", "keep"] },
        "air_purifier_airflow": { "type": "string", "enum": ["auto", "low", "med", "high", "keep"] }
      },
      "required": ["power", "mode", "target_temperature", "air_volume", "air_direction"]
    },
    "reasoning": {
      "type": "string",
      "description": "空調工学的・空間配置的観点からの判断推論（成層化・不快指数の評価）"
    },
    "user_message_ja": {
      "type": "string",
      "description": "フロアマップUIやログに表示する、ユーザー向けのわかりやすい日本語説明（1〜2行）"
    }
  },
  "required": ["should_change", "commands", "reasoning", "user_message_ja"]
}
```

---

## 4. 安全ガード機構（SafetyGuard 仕様）

AIの出力が直接エアコンに送られる前に、以下のガードレール層を必ず通過させる。

1. **チャタリング防止（Deadband & Min Interval）**:
   - 前回パラメータ変更から **15分未満** の場合、`should_change` が true であっても緊急停止（異常高温/低温）以外は変更をブロックする。
   - 人のいるエリアの温度変化が **±0.3℃以内** かつ DI変化が軽微な場合、変更不要（`should_change = false`）として維持する。
2. **ハードリミットバリデーション**:
   - 冷房設定温度: 24.0℃ 〜 28.5℃ の範囲外への設定は自動クリップする。
   - 暖房設定温度: 19.0℃ 〜 24.0℃ の範囲外への設定は自動クリップする。
3. **フォールバック**:
   - Gemini API 呼び出し失敗（タイムアウト・500エラー）時は、現在のエアコン運転をそのまま継続し、プロセスを落とさない。

---

## 5. 提案とレビュー（自動運転の二段の判断）

自動運転の周では、一次判断は「提案」だけを出し、エアコンを操作しない。提案が「変えたほうがいい」か「迷う」のときだけ上位のモデルがレビューし、レビューで決まった内容だけを書き込む。

### 5.1 対象と設定
- 対象は自動運転の周（`force` なし・体感の申告なし）だけ。ユーザーが操作を求めた経路（Web UI の Tune、MCP、Alexa、CLI の `tune`。体感の申告を含む）は、一次判断をこれまでどおりそのまま適用する。
- `REVIEW_ENABLED`（既定 `false`）が `true` のとき二段にする。`false` なら一次判断をそのまま適用する（モック・開発用。本番の compose では `true` にする）。
- レビューは一次判断と別のプロジェクトのキーを使う: `GEMINI_REVIEW_API_KEY`、`GEMINI_REVIEW_MODEL`（既定 `gemini-4-hydrogen`）、`GEMINI_REVIEW_FALLBACK_MODEL`（既定 `gemini-3.8-flash`。同じキーで呼ぶ）、`REVIEW_MAX_PER_DAY`（既定 48。2台の合計）。
- `REVIEW_ENABLED=true` でキーが空のときは、起動時に警告を出し、自動運転の周は操作しない（一次判断の適用に戻さない）。起動時に、レビューのモデル名と有効かどうかを1行ログに出す（キーは出さない）。

### 5.2 一次判断（提案）
- 応答スキーマに `uncertain`（boolean。判断に迷うとき true）を足す。プロンプトには「材料が食い違う・境目にいる・前回の操作の効果がまだ分からないときは true」と書く。
- Gemini が失敗したときの内蔵ルールの判断も、同じく提案として扱う（`uncertain` は false）。
- 提案に季節ガード・SafetyGuard・チャタリング防止・モード切替の待機・デッドバンド・stale の検査（以下「安全装置」）を通し、残った提案を「実効の提案」とする。季節ガードが暖房へ切り替える指示（5.3 の例外）は、通常の提案と区別して持つ。

### 5.3 レビューを呼ぶ条件
次の両方を満たすときだけ呼ぶ。
1. 実効の提案に変更が残っている、または「迷う」に当たる。「迷う」は、一次判断の `uncertain` が true か、コードで判定する次の数値条件のどれか。
   - 居住域が快適域の外にある（DI が 60 未満か 75 超）
   - 前回の書き込みから居住域の温度が 1.5℃ 以上動いた
2. エアコンが変更間隔・モード切替の待機中でなく、最新の状態が取れている（待機中・stale なら、レビューしても書き込めないので呼ばない）。

呼ばなかったときは操作しない（記録に理由を残す）。季節ガードが冷房・除湿・送風を暖房へ切り替える指示（居住域が冷えているときだけ出る）は、安全のための規則なので、レビューを待たずに適用する。レビューを呼べないときも同じ。

### 5.4 レビューの入出力
- 入力:
  - 一次判断と同じスナップショット・時間帯（就寝中か）・季節
  - この機器の直近の記録（既定 12 件）と、居住域の温度・DI の直近 3 時間の変化量
  - 直近の書き込み・モード変更からの経過時間
  - 安全装置の許容範囲（冷房・暖房の設定温度の範囲、変更間隔）
  - 提案（コマンド・理由・`uncertain`）と、「迷う」に当たった数値条件
  - 安全装置が提案から落とした項目とその理由
- 出力スキーマ: `verdict`（`approve` | `modify` | `reject`）、`commands`（一次判断と同じ形。`modify` のときの最終コマンド）、`reasoning`、`user_message_ja`。
- 指示: 提案をそのまま認めず、数値（居住域の温湿度・DI・外気・直近の推移）で確かめる。運転モード安定維持など、一次判断と同じ原則を守る。家族構成の自由記述（`household.notes`）は理由に書き写さない。

### 5.5 最終の操作
- `approve` は提案のコマンド、`modify` はレビューのコマンド、`reject` は操作なし。
- 最終のコマンドにも安全装置をもう一度通してから書き込む（レビューの結果が安全装置を素通りしない）。季節ガードの暖房への切り替えは、レビューの結果によらず最後に優先する。
- レビューが失敗した（時間切れ 30 秒・5xx・429・不正な JSON。5xx と接続エラーは予備のモデルで1回やり直す）、または1日の上限に達したときは、操作しない。一次判断の適用には戻さない。
- 1日の回数は、呼ぶ前に数える（失敗した呼び出しと、予備のモデルでのやり直しも1回と数える）。日本時間の日付ごとに `data/` の状態ファイルに残し、起動時に読み直す（再起動で数え直しにならない）。3回続けて失敗したら、その日はレビューを止める。
- レビューはコントローラーの排他ロックの外で待つ。スナップショットと一次判断のあとで一度ロックを放し、レビューが返ったらロックを取り直して、機器の状態と変更履歴が変わっていないかを確かめてから書き込む。変わっていたら操作しない（手動操作が優先）。これで、Web UI・Alexa の操作がレビューの間待たされない。

### 5.6 記録
`decisions.jsonl` の1行に、これまでの項目に加えて次を残す。
- `proposal`: 判断元（gemini / rule）、`should_change`、`uncertain`、当たった数値条件、コマンド、理由
- `review`: `status`（`ok` | `skipped` | `failed` | `limit` | `no_key` | `stale_state`）、モデル、`verdict`、理由、所要時間（ms）、失敗の種類（HTTP の状態コードか例外の型名だけ）
- `commands`・`written`・`reasoning`: 最終の操作とその理由（レビューした周はレビューの理由）
- `message_ja`: 見送った理由を含む、人が読む日本語の一文（例「迷いがなく変更もないため、レビューしませんでした」「1日のレビューの上限に達したため、操作しません」）

`GET /api/decisions?limit=&device=` は新しい順に記録を返す（既定 50 件、上限 500 件。退避した `.1` も読む。`device` は間取りにある機器の ID だけを受け付ける）。公開範囲はほかの API と同じ（Tailscale と Cloudflare Access の後ろ）。Web UI はこの一覧で「提案 → レビュー → 操作」とその理由を表示し、操作なしが続いているとき（3周以上）と、その日のレビューの残り回数も見せる。キーや認証情報、例外の文字列は記録にも応答にも含めない。
