# デバイス連携アダプタ詳細仕様書（Adapters Specification）

プロジェクト: `sharp-aircon-controller`  
版数: 1.0.0  
作成日: 2026-10-31  

---

## 1. ECHONET Lite 通信仕様

ECHONET Lite は UDP ポート `3610` を使用し、バイナリ電文（EHD, TID, EDATA）を送受信する。

### 1.1 基本電文フォーマット
```
+---------+---------+---------+---------+-------------------------+
| EHD (2) | TID (2) | SEOJ(3) | DEOJ(3) | EDATA (ESV + OPC + EPC) |
+---------+---------+---------+---------+-------------------------+
```
- **EHD1, EHD2**: `0x10, 0x81`（ECHONET Lite 規格）
- **TID**: トランザクションID（任意の2バイトシーケンス番号）
- **SEOJ**（送信元オブジェクト）: `0x05, 0xFF, 0x01`（管理・コントローラー）
- **DEOJ**（送信先オブジェクト）:
  - エアコン: `0x01, 0x30, 0x01`
  - 空気清浄機: `0x01, 0x35, 0x01`
  - ノードプロファイル（ディスカバリ用）: `0x0E, 0xF0, 0x01`
- **ESV**（サービスコード）:
  - `0x62`: プロパティ値読み出し要求（Get）
  - `0x72`: プロパティ値読み出し応答（Get_Res）
  - `0x61`: プロパティ値書き込み要求・応答要（SetC）
  - `0x71`: プロパティ値書き込み応答（Set_Res）

### 1.2 エアコン（クラスコード `0x0130`）主要プロパティ

| EPC | プロパティ名 | 型・サイズ | 値の意味 |
|---|---|---|---|
| `0x80` | 動作状態 | 1 byte | `0x30`: ON, `0x31`: OFF |
| `0xB0` | 運転モード | 1 byte | `0x41`: 自動, `0x42`: 冷房, `0x43`: 暖房, `0x44`: 除湿, `0x45`: 送風 |
| `0xB3` | 設定温度 | 1 byte | `0x00`〜`0x32` (0〜50℃、1℃単位または0.5℃単位) |
| `0xA0` | 風量設定 | 1 byte | `0x41`: 自動, `0x31`: 微風, `0x32`: 弱, `0x33`: 中, `0x35`: 強 |
| `0xA4` | 上下風向設定 | 1 byte | `0x41`: 自動, `0x42`: 水平, `0x43`: 下向き |
| `0xBB` | 室内吸込温度 | 1 byte (signed) | 摂氏温度（-127℃〜125℃） |
| `0xBE` | 室外温度 | 1 byte (signed) | 摂氏温度 |

### 1.3 空気清浄機（クラスコード `0x0135`）主要プロパティ

| EPC | プロパティ名 | 型・サイズ | 値の意味 |
|---|---|---|---|
| `0x80` | 動作状態 | 1 byte | `0x30`: ON, `0x31`: OFF |
| `0xA0` | 風量設定 | 1 byte | `0x41`: 自動, `0x31`: 微風, `0x32`: 弱, `0x35`: 強 |
| `0xBA` | 相対湿度計測値 | 1 byte | 0〜100% |
| `0xBB` | 室内温度計測値 | 1 byte (signed) | 摂氏温度 |
| `0xC1` | 汚れ検知状態 | 1 byte | `0x41`: 汚れあり, `0x42`: 汚れなし |

### 1.4 ディスカバリ（自動検出）手順
1. コントローラー起動時、UDPマルチキャストアドレス `224.0.23.0:3610` に向けて、DEOJ `0x0E, 0xF0, 0x01`（ノードプロファイル）、EPC `0xD6`（自ノードインスタンスリストS）の Get 要求を送信する。
2. 応答した各機器のインスタンスリストから `0x01, 0x30`（エアコン）および `0x01, 0x35`（空気清浄機）を持つIPアドレスを特定し、キャッシュする。

---

## 2. SwitchBot API 通信仕様

### 2.1 認証ヘッダー（API v1.1）
SwitchBot Open API は HMAC-SHA256 署名を要求する。
```python
import time, uuid, hmac, hashlib, base64

token = "YOUR_TOKEN"
secret = "YOUR_SECRET"
nonce = str(uuid.uuid4())
t = str(round(time.time() * 1000))
string_to_sign = f"{token}{t}{nonce}"

sign = base64.b64encode(
    hmac.new(secret.encode('utf-8'), string_to_sign.encode('utf-8'), hashlib.sha256).digest()
).decode('utf-8')

headers = {
    "Authorization": token,
    "sign": sign,
    "nonce": nonce,
    "t": t,
    "Content-Type": "application/json"
}
```

### 2.2 温湿度計ステータス取得
- **エンドポイント**: `GET https://api.switch-bot.com/v1.1/devices/{deviceId}/status`
- **レスポンス例**:
```json
{
  "statusCode": 100,
  "body": {
    "deviceId": "C1234567890A",
    "deviceType": "Meter",
    "hubDeviceId": "...",
    "humidity": 55,
    "temperature": 23.8,
    "battery": 98
  },
  "message": "success"
}
```

### 2.3 赤外線エアコン操作（バックアップ用）
- **エンドポイント**: `POST https://api.switch-bot.com/v1.1/devices/{airconDeviceId}/commands`
- **リクエストBody例**:
```json
{
  "command": "setAll",
  "parameter": "25,2,1,on",
  "commandType": "command"
}
```
※パラメータ仕様: `{温度},{モード:1=auto,2=cool,3=dry,4=fan,5=heat},{風量:1=auto,2=low,3=med,4=high},{電源:on/off}`
