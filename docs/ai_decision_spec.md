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
