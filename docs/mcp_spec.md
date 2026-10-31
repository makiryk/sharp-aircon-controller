# MCP サーバーツール詳細設計書（Model Context Protocol Specification）

プロジェクト: `sharp-aircon-controller`  
版数: 1.0.0  
作成日: 2026-10-31  

---

## 1. 概要
Claude Desktop や Antigravity 等の LLM クライアントから、家庭内のエアコン・空気清浄機・SwitchBot温湿度計の状態取得、操作、自動診断を実行できるようにする標準 MCP ツール群を定義する。

通信プロトコル: `stdio` または `SSE (Server-Sent Events)`  
実装ライブラリ: `mcp` (Official Python SDK)

---

## 2. 公開ツール一覧

### 2.1 `get_climate_metrics`
部屋全体のリアルタイム環境データ（SwitchBot、空気清浄機、エアコン吸込口、外気）および空間配置サマリーを取得する。

- **引数**: なし
- **レスポンス例**:
```json
{
  "timestamp": "2026-10-31T14:30:00+09:00",
  "summary": "メインソファ: 23.5℃/58% (快適), 空気清浄機: 24.0℃/60%, エアコン吸込: 27.8℃/50%, 外気: 31.5℃",
  "sensors": [
    {
      "id": "meter_switchbot_sofa",
      "name": "SwitchBot温湿度計（メインソファ）",
      "temperature": 23.5,
      "humidity": 58,
      "discomfort_index": 70.8,
      "location": "seating (0.8m)",
      "is_human_zone": true
    },
    {
      "id": "air_purifier_sharp",
      "name": "SHARP空気清浄機",
      "temperature": 24.0,
      "humidity": 60,
      "discomfort_index": 71.9,
      "location": "floor (0.2m)"
    },
    {
      "id": "aircon_sharp",
      "name": "SHARPエアコン吸込口",
      "temperature": 27.8,
      "humidity": 50,
      "discomfort_index": 76.5,
      "location": "ceiling (2.3m)"
    }
  ],
  "vertical_temp_diff": 4.3
}
```

### 2.2 `get_aircon_state`
エアコンおよび空気清浄機の現在の詳細運転パラメータを取得する。

- **引数**: なし
- **レスポンス例**:
```json
{
  "power": "on",
  "operation_mode": "cool",
  "target_temperature": 26.0,
  "air_volume": "auto",
  "air_direction": "horizontal",
  "internal_temperature": 27.8,
  "outdoor_temperature": 31.5,
  "air_purifier": {
    "power": "on",
    "air_volume": "auto",
    "humidity": 60
  }
}
```

### 2.3 `set_aircon_mode`
エアコンの運転パラメータを直接設定する。

- **引数**:
  - `power` (string, optional): `"on"` または `"off"`
  - `mode` (string, optional): `"cool"`, `"heat"`, `"dry"`, `"fan"`, `"auto"`
  - `temperature` (number, optional): 目標設定温度（例: `26.5`）
  - `air_volume` (string, optional): `"auto"`, `"low"`, `"med"`, `"high"`, `"silent"`
  - `air_direction` (string, optional): `"auto"`, `"horizontal"`, `"upper"`, `"lower"`
- **レスポンス例**:
```json
{
  "success": true,
  "message": "エアコン設定を反映しました: モード=冷房, 設定温度=26.0℃, 風量=微風, 風向=水平"
}
```

### 2.4 `get_floor_map`
ルンバ風フロアマップの現在の間取り・家具・機器配置データを取得する。

- **引数**: なし
- **レスポンス例**: `data/layout.json` の内容（部屋サイズ、家具位置、機器座標、高さ、人の居場所属性）

### 2.5 `run_ai_auto_tune`
現在の空間温湿度データとフロアマップをもとに Gemini AI による診断と最適制御を即座に実行する。

- **引数**:
  - `force` (boolean, optional, default: false): チャタリング防止インターバルをスキップして強制適用するかどうか
- **レスポンス例**:
```json
{
  "executed": true,
  "reasoning": "ソファ着座域が23.5℃と過冷却傾向のため、冷房設定を26.0℃に微調整し、風向を水平にして居住エリアへの冷気直撃を回避しました。",
  "user_message": "ソファ周りが冷えすぎていたため、風向を水平にして冷気の直撃を防ぎました。",
  "commands_applied": {
    "mode": "cool",
    "target_temperature": 26.0,
    "air_volume": "low",
    "air_direction": "horizontal"
  }
}
```
