# システム基本設計書（Architecture & System Design）

プロジェクト: `sharp-aircon-controller`  
版数: 1.0.0  
作成日: 2026-10-31  

---

## 1. 全体アーキテクチャ

本システムは、責務の分離と拡張性を重視したレイヤード／クリーンアーキテクチャを採用する。

```
                    ┌──────────────────────────────────────────────┐
                    │               Presentation Layer             │
                    │  ┌──────────────────────┐  ┌──────────────┐  │
                    │  │ ルンバ風フロアマップ │  │  MCP Server  │  │
                    │  │ Web UI (Canvas/SVG)  │  │ (Claude/agy) │  │
                    │  └──────────┬───────────┘  └───────┬──────┘  │
                    │  ┌──────────▼──────────────────────▼──────┐  │
                    │  │        FastAPI REST / WebSocket       │  │
                    │  └──────────────────┬─────────────────────┘  │
                    └─────────────────────┼────────────────────────┘
                                          │
                    ┌─────────────────────▼────────────────────────┐
                    │               Application Layer              │
                    │  ┌────────────────────────────────────────┐  │
                    │  │ Auto Climate Controller (Scheduler)    │  │
                    │  └──────┬───────────────────────────┬─────┘  │
                    │         │                           │        │
                    │  ┌──────▼──────────┐         ┌──────▼─────┐  │
                    │  │ClimateAggregator│         │ SafetyGuard│  │
                    │  │(空間温湿度統合) │         │(変更制限等)│  │
                    │  └──────┬──────────┘         └────────────┘  │
                    └─────────┼────────────────────────────────────┘
                              │
                    ┌─────────▼────────────────────────────────────┐
                    │                 Domain Layer                 │
                    │  ┌────────────────────────────────────────┐  │
                    │  │ AI Decision Engine (Gemini Client)     │  │
                    │  │ - サーマルコンフォート計算 (DI, 成層化)│  │
                    │  │ - 空間配置を考慮した最適制御推論       │  │
                    │  └────────────────────────────────────────┘  │
                    └─────────────────────┬────────────────────────┘
                                          │
                    ┌─────────────────────▼────────────────────────┐
                    │             Infrastructure Layer             │
                    │  ┌──────────────┐  ┌─────────────┐  ┌─────┐  │
                    │  │ ECHONET Lite │  │  SwitchBot  │  │気象 │  │
                    │  │ Client (UDP) │  │  Open API   │  │ API │  │
                    │  └──────┬───────┘  └──────┬──────┘  └──┬──┘  │
                    └─────────┼─────────────────┼────────────┼─────┘
                              ▼                 ▼            ▼
                          SHARP家電         SwitchBot     外部気象
                        (エアコン/空清)    (温湿度計/Hub)
```

---

## 2. ディレクトリ・モジュール構成

```
sharp-aircon-controller/
├── docs/                       # 設計書・仕様書
│   ├── requirements.md         # 要件定義書
│   ├── architecture.md         # システムアーキテクチャ設計書（本書）
│   ├── adapters_design.md      # ECHONET Lite / SwitchBot アダプタ仕様書
│   ├── ai_decision_spec.md     # Gemini AI 推論・プロンプト設計書
│   ├── mcp_spec.md             # MCP ツール仕様書
│   └── map_ui_spec.md          # フロアマップ UI 仕様書
├── src/
│   ├── __init__.py
│   ├── config.py               # 設定読み込み（.env, layout.json パス等）
│   ├── domain/                 # ドメインモデル・データクラス
│   │   ├── __init__.py
│   │   ├── climate.py          # 温湿度・環境スナップショット定義
│   │   ├── layout.py           # 空間配置・フロアマップデータ構造
│   │   └── aircon.py           # エアコン運転モード・操作コマンド定義
│   ├── adapters/               # 外部インターフェースアダプタ
│   │   ├── __init__.py
│   │   ├── echonet/            # ECHONET Lite 通信クライアント (UDP)
│   │   │   ├── client.py
│   │   │   ├── aircon.py
│   │   │   └── air_purifier.py
│   │   ├── switchbot/          # SwitchBot Open API クライアント
│   │   │   └── client.py
│   │   └── weather/            # 気象 API (Open-Meteo) クライアント
│   │       └── client.py
│   ├── core/                   # アプリケーション・統合ロジック
│   │   ├── __init__.py
│   │   ├── aggregator.py       # 温湿度と空間配置データの集約
│   │   ├── ai_engine.py        # Gemini API 推論実行エンジン
│   │   ├── safety_guard.py     # チャタリング防止・安全リミッター
│   │   └── scheduler.py        # 定期監視・自動運転コントローラー
│   ├── web/                    # ルンバ風マップ Web UI バックエンド/フロント
│   │   ├── __init__.py
│   │   ├── app.py              # FastAPI サーバー
│   │   └── static/             # HTML / JS / CSS (Canvas/SVG UI)
│   │       ├── index.html
│   │       ├── app.js
│   │       └── style.css
│   ├── mcp/                    # Model Context Protocol サーバー
│   │   ├── __init__.py
│   │   └── server.py
│   └── cli.py                  # CLI コマンドランナー
├── tests/                      # テストスイート（単体・モックテスト）
├── pyproject.toml              # パッケージ・依存関係定義
└── README.md
```

---

## 3. 空間配置データモデル（Layout Data Model）

ルンバ風マップ上で指定される部屋・家具・IoT機器の配置情報は、JSON形式（`data/layout.json`）で永続化される。

```json
{
  "room": {
    "name": "Living Room",
    "width_meters": 6.0,
    "depth_meters": 4.5,
    "grid_size": 0.5
  },
  "furniture": [
    {
      "id": "sofa_01",
      "type": "sofa",
      "name": "メインソファ",
      "x": 3.0,
      "y": 2.5,
      "width": 2.0,
      "depth": 0.9,
      "is_human_presence_zone": true
    },
    {
      "id": "window_south",
      "type": "window",
      "name": "南側大窓",
      "x": 5.8,
      "y": 1.0,
      "width": 0.2,
      "depth": 2.5,
      "has_solar_radiation": true
    }
  ],
  "devices": [
    {
      "id": "aircon_sharp",
      "type": "sharp_aircon",
      "name": "SHARPエアコン",
      "x": 0.2,
      "y": 2.0,
      "height_level": "ceiling",
      "height_meters": 2.3,
      "blow_direction_deg": 90,
      "ip_address": "192.168.1.50"
    },
    {
      "id": "air_purifier_sharp",
      "type": "sharp_air_purifier",
      "name": "SHARP空気清浄機",
      "x": 0.5,
      "y": 4.0,
      "height_level": "floor",
      "height_meters": 0.2,
      "ip_address": "192.168.1.51"
    },
    {
      "id": "meter_switchbot_sofa",
      "type": "switchbot_meter",
      "name": "SwitchBot温湿度計（ソファ横）",
      "x": 3.0,
      "y": 2.5,
      "height_level": "seating",
      "height_meters": 0.8,
      "is_primary_human_point": true,
      "device_id": "C1234567890A"
    }
  ]
}
```

### 高さ区分（Height Levels）
- `floor`: 床面（0.0〜0.3m）- 冷気の沈降、底冷え検知
- `seating`: 着座域（0.6〜1.0m）- ソファ・椅子・ベッド等の人の主要体感域（最重要評価点）
- `standing`: 立位域（1.4〜1.7m）- 立位時の頭部体感
- `ceiling`: 天井付近（2.0m以上）- エアコン吸込口、熱気・暖気の滞留域

---

## 4. データ集約モデル（Climate Spatial Snapshot）

AI判定エンジンに渡される統合スナップショットのデータ構造。

```python
from dataclasses import dataclass
from typing import List, Optional
from datetime import datetime

@dataclass
class SensorMetric:
    device_id: str
    name: str
    temperature: float      # ℃
    humidity: float         # %
    heat_index: float       # 不快指数 (DI)
    x: float
    y: float
    height_meters: float
    height_level: str       # floor / seating / standing / ceiling
    is_human_point: bool
    is_solar_point: bool

@dataclass
class AirconState:
    is_on: bool
    operation_mode: str     # cool / heat / dry / fan / auto
    target_temperature: float
    air_volume: str         # auto / low / med / high
    air_direction: str      # auto / upper / horizontal / lower
    internal_temperature: float  # 本体吸込温度

@dataclass
class ClimateSpatialSnapshot:
    timestamp: datetime
    sensors: List[SensorMetric]
    aircon: AirconState
    outdoor_temperature: Optional[float]
    outdoor_humidity: Optional[float]
    
    # 算術指標
    temp_min: float
    temp_max: float
    vertical_temp_diff: float   # 天井付近と着座域/床面の上下温度差 (成層化度)
    human_point_temp: float     # 人がいる主要ポイントの温度
    human_point_humidity: float # 人がいる主要ポイントの湿度
    human_point_di: float       # 人がいる主要ポイントの不快指数
```
