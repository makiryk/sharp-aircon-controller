# Home Assistant 経由の機器連携と状況の公開（設計書）

プロジェクト: `sharp-aircon-controller`
対象: OCI の VM（`oci-aircon`）で動く本番構成
関係するリポジトリ: `ha-pi-mcp`（自宅の Raspberry Pi の Home Assistant。以下 HA）

---

## 1. 目的と構成
VM は自宅 LAN（192.168.0.0/16）に届かないので、エアコンと空気清浄機を ECHONET Lite で直接読めない。HA は ECHONET Lite の統合（`hems_echonet_lite`）でこの3台を取り込んでいるので、VM は HA の REST API を通して機器を読み書きする。あわせて、VM の状況を HA のエンティティとして出し、Claude は HA の MCP で読む。

```
                         Tailscale（tailnet）
  ┌──────────── OCI VM ────────────┐          ┌──────────── 自宅 ─────────────────────┐
  │ sharp-aircon-controller         │  REST    │ HA（Pi、100.64.0.10:80）            │
  │  HomeAssistantClient ───────────┼─────────▶│  climate / fan / switch / sensor       │
  │                                 │ (トークン)│        │ ECHONET Lite（LAN）           │
  │  GET /api/summary ◀─────────────┼──────────┤  RESTful センサー（5分ごと）           │
  └─────────────────────────────────┘          │        ▼                               │
                                               │  エアコン2台・空気清浄機               │
                                               │  MCP Server ──▶ Claude（Code・claude.ai）│
                                               └────────────────────────────────────────┘
```

| 向き | 用途 | 認証 |
|---|---|---|
| VM → HA | 機器の状態の読み取り、操作（サービスの呼び出し） | HA の VM 用ユーザーの長期アクセストークン |
| HA → VM | VM の状況の読み取り（`GET /api/summary`） | なし（tailnet の中だけで届く。4章の ACL） |
| Claude → HA | 状況と機器の状態の読み取り | ha-pi-mcp の OAuth と MFA（変更なし） |

切り替えは `.env` の `DEVICE_BACKEND`（`echonet`／`homeassistant`、既定は `echonet`）で行う。手元の PC で動かすときは今までどおり ECHONET Lite を直接使う。

## 2. VM 用の HA ユーザーとトークン
| 項目 | 決定 | 理由 |
|---|---|---|
| ユーザー | `<AIRCON_VM_USER>`。管理者にしない | 2.3 のとおり、管理者でなくてもサービスの呼び出しと状態の読み取りはできる。管理者にすると設定の変更やイベントの発行までできてしまう |
| 「ローカルネットワークからのみ」 | オフ | VM の要求は Tailscale のアドレス（100.64.0.0/10）から来るが、HA はこれをローカルとみなさない（ha-pi-mcp 設計 3.6）。オンだと要求が拒まれる |
| パスワード | パスワードマネージャーで作る20文字以上の乱数。MFA を付ける | トークンの発行のときに1回ログインするだけ。外からのログインの流れ（ha-pi-mcp 設計 2.1）で試されうるので、ほかの外向きユーザーと同じ守りにする |
| トークン | 長期アクセストークン1本。名前は `oci-aircon` | 発行はユーザーが HA のプロフィール画面で行い、ローカルの `.env` の `HA_TOKEN` に貼る。AI は値を見ない。VM へは `.env` ごと読まずに送る |
| 置き場所 | VM の `.env`（`HA_URL=http://100.64.0.10`、`HA_TOKEN`） | SwitchBot や Gemini のキーと同じ扱い |
| 失効 | HA のユーザー画面でトークンを消すか、ユーザーを無効にする | 無効にすると、そのユーザーのトークンはすべて拒まれる（ha-pi-mcp 設計 3.4 で確認済みの挙動） |

### 2.1 トークンで何ができるか（漏れたときの範囲）
- HA の REST API は、管理者でないユーザーにもサービスの呼び出しを許し、ユーザーやエンティティごとの制限が無い（`homeassistant/components/api/__init__.py` の `APIDomainServicesView.post` に権限の確認が無い。2026-12-14 にソースで確認）。つまり、漏れたトークンで家の HA の機器はすべて操作できる。
- 状態の書き込み（`POST /api/states`）とイベントの発行（`POST /api/events`）は管理者だけ（同じファイルで確認）。設定の変更もできない。
- トークンが使えるのは、HA に届く経路からだけ。インターネットからは ha-pi-mcp のトンネルとエッジの WAF が `/api/mcp` などの許可パス以外を塞いでいる（ha-pi-mcp 設計 2.1・2.2）ので、`/api/services` には届かない。届くのは LAN と tailnet から。
- このため、VM が乗っ取られたときの範囲は「HA の機器の操作」になる。IPsec の案（LAN 全体に届く）より狭い。さらに4章の ACL で、VM から届く先を HA の 80 番だけにする。

### 2.2 気づき方
- HA の操作の記録（ログブック）に、VM の操作は `<AIRCON_VM_USER>` の名前で残る。
- VM の判断の記録（`data/decisions.jsonl`）と突き合わせれば、VM が出していない操作が `<AIRCON_VM_USER>` の名前で起きたことに気づける。自動の照合は作らない（範囲外）。

## 3. HA アダプター（`src/adapters/homeassistant/client.py`）
`EchonetClient` と同じメソッド（`get_aircon_state`、`set_aircon_state`、`get_air_purifier_state`、`set_air_purifier_state`）を持つ `HomeAssistantClient` を作る。集約・判断・安全装置のコードは変えない。

### 3.1 機器とエンティティの対応
レイアウトの機器（`DeviceItem`）に `ha_entities` を足す（任意。`DEVICE_BACKEND=homeassistant` のときは、エアコンと空気清浄機に必須）。エンティティ ID は名前の決まりから推さず、設定に明示する。本番のレイアウト（`deploy/secrets/layout.json`）の例:

```json
{"id": "aircon_living", "type": "sharp_aircon", "ip_address": "192.168.100.103",
 "ha_entities": {"climate": "climate.living_aircon",
                 "plasmacluster": "switch.living_aircon_air_purification_mode_setting",
                 "outdoor_temperature": "sensor.living_aircon_measured_outdoor_air_temperature"}}
{"id": "purifier_living", "type": "sharp_air_purifier", "ip_address": "192.168.100.107",
 "ha_entities": {"fan": "fan.living_air_purifier",
                 "temperature": "sensor.living_air_purifier_temperature",
                 "humidity": "sensor.living_air_purifier_humidity",
                 "pm25": "sensor.living_air_purifier_pm2_5",
                 "air_pollution": "binary_sensor.living_air_purifier_air_pollution_detection_status",
                 "illuminance": "binary_sensor.living_air_purifier_illuminance"}}
```

既存のメソッドは機器を IP で受け取るので、アダプターはレイアウトから IP → `ha_entities` の表を作って引く（呼び出し側を変えないため）。表に無い IP は `ValueError`。

### 3.2 読み取り（エアコン）
`GET /api/states/<entity_id>` で読む。

| `AirconState` | HA | 変換 |
|---|---|---|
| `is_on` | climate の state | `off` 以外なら True |
| `operation_mode` | climate の state | `auto`・`cool`・`heat`・`dry` はそのまま、`fan_only` → `fan`。`off` のときは `other`（HA は止まっているときのモードを出さないため） |
| `target_temperature` | 属性 `temperature` | そのまま（自動運転で null なら None）。0〜50 の外なら None |
| `air_volume` | 属性 `fan_mode` | `auto` → `auto`、`level_1` → `silent`、`level_2` → `low`、`level_3`・`level_4` → `med`、`level_5`〜`level_8` → `high`（今の `VOLUME_LEVELS` と同じ） |
| `air_direction` | — | 常に None（SHARP の機種は上下風向 A4 を返さず、HA にも無い。今の実機の値と同じ） |
| `internal_temperature` | 属性 `current_temperature` | 数値でなければ読み取りの失敗 |
| `outdoor_temperature` | `outdoor_temperature` のセンサー | `unknown`・`unavailable`・数値でない値は None |
| `plasmacluster` | `plasmacluster` のスイッチ | `on` → True、`off` → False、ほかは None |

読み取りの失敗（例外にして、集約の stale の仕組みに任せる）:
- climate が `unavailable`・`unknown`、HTTP が 200 以外、接続の失敗、5秒のタイムアウト。
- 鮮度: climate の `last_reported`（無ければ `last_updated`）が 15 分（集約の `MAX_AGE`）より古い。HA が機器から読めなくなっても state をしばらく保つ場合に、古い値を今の値として使わないため。
- 401 は「トークンが無効」と分かる文言でログに残す（直すのは人）。

### 3.3 書き込み（エアコン）
`POST /api/services/<domain>/<service>` を、次の順に呼ぶ。どれかが 200 以外なら、そこで止めて False を返す（後の呼び出しはしない）。

| 引数 | サービス | 値 |
|---|---|---|
| `power="off"` | `climate.turn_off` | ほかの引数があっても、止めるときは止めるだけにする（今の scheduler の「止めるときは off だけを送る」と同じ） |
| `mode`（`power` が `off` でない） | `climate.set_hvac_mode` | `fan` → `fan_only`、ほかはそのまま。`other` は `ValueError` |
| `power="on"` で `mode` なし | `climate.turn_on` | — |
| `temp` | `climate.set_temperature` | 0〜50 の整数だけ（今と同じ検証） |
| `volume` | `climate.set_fan_mode` | `auto` → `auto`、`silent` → `level_1`、`low` → `level_2`、`med` → `level_3`、`high` → `level_5`（今の書き込みの代表値と同じ） |
| `direction` | — | 書かずに、警告をログに残す（読めない値は確かめられないため。判断側は `air_direction` が None の機種に風向を出さないので、通常は来ない） |
| `plasmacluster` | `switch.turn_on`／`switch.turn_off` | `plasmacluster` のエンティティが設定に無ければ `ValueError` |

- 書き込みは再試行しない（接続の失敗だけ1回やり直す）。どの呼び出しも同じ値を何度送っても結果が変わらない操作だが、二重に送った記録を残さないため。
- HA のサービスが成功しても、機器の状態が HA に反映されるまで遅れることがある【未検証の仮説】。今の scheduler は次の周期（10分）で読み直すので、書き込みの直後に読み直して確かめることはしない。

### 3.4 空気清浄機
| 項目 | HA | 変換 |
|---|---|---|
| `is_on` | fan の state | `on` → True |
| `air_volume` | fan の `preset_mode`・`percentage` | preset が `auto` なら `auto`。そのほかは percentage ÷ 12.5 を段階（1〜8）にし、1〜2 → `low`、3〜4 → `med`、5〜8 → `high` |
| `temperature`・`humidity`・`pm25` | 各センサー | 数値でなければ None。湿度は 0〜100 の外なら None |
| `air_quality` | `air_pollution` の binary_sensor | `on` → `dirty`、ほかは `clean` |
| `illuminance` | `illuminance` の binary_sensor | `on` → `bright`、`off` → `dark`、ほかは None |
| `humidifying` | — | 常に None（HA の統合が SHARP 独自の F3 を出さない） |

書き込み: `volume="auto"` → `fan.set_preset_mode`（`auto`）、`low`／`med`／`high` → `fan.set_percentage`（25／37.5／62.5。段階 2・3・5）。`humidification` と `mode`（SHARP 独自の F3）は HA 経由では使えないので `ValueError`（「HA 経由では加湿とモードの切り替えはできません」）。自動制御はこの2つを出さない（出すのは手動の CLI・MCP・Web だけ）ので、自動運転には影響しない。

### 3.5 そのほか
- `discover_devices` は HA 経由では使わない（`NotImplementedError`）。機器の発見は HA が行う。
- 起動時に、設定にあるエンティティがすべて HA にあるかを1回確かめ、無いものを警告に出す（起動は止めない。無い機器は読み取りの失敗として stale になる）。
- HTTP は標準ライブラリか、既に依存にある `httpx` を使う。新しい依存は足さない。
- モックモードは今のまま（`EchonetClient(mock_mode=True)`）。

## 4. Tailscale ACL
今の tailnet のポリシーは既定の「全許可」（2026-12-14、手元の端末に配られたパケットフィルタで確認）。このままだと VM から tailnet のすべての機器（この PC を含む）に届く。VM にタグを付け、VM から出られる先を HA の 80 番だけにする。

ポリシーの案（Tailscale の管理画面の Access controls。ユーザーが反映する）:

```jsonc
{
  "tagOwners": { "tag:aircon-vm": ["autogroup:admin"] },
  "grants": [
    // 人の端末（タグの無い端末）は今までどおりすべてに届く
    { "src": ["autogroup:member"], "dst": ["*"], "ip": ["*"] },
    // VM は HA の HTTP だけ
    { "src": ["tag:aircon-vm"], "dst": ["100.64.0.10"], "ip": ["tcp:80"] }
  ]
  // ssh・nodeAttrs など既存の項目はそのまま残す
}
```

- VM で `sudo tailscale up --advertise-tags=tag:aircon-vm --accept-routes=false --accept-dns=false` を実行してタグを付ける（タグの付いた端末は、人の所有から外れ、`autogroup:member` に入らない）。
- HA（人の所有の端末）から VM の 8000 番へは、1行目の規則で届く。PC から VM への SSH と UI の閲覧も同じ。
- 反映の後、VM から HA の 80 番に届き、PC（100.64.0.30）の任意のポートに届かないことを確かめる（受け入れの検証 5）。
- 既存の規則（Tailscale SSH の `ssh` の項目など）を消さないよう、管理画面の今のポリシーを写してから足す。反映の差分は G2' の後にユーザーに見せる。

## 5. 状況の公開
### 5.1 VM の要約 API（`GET /api/summary`）
機器や SwitchBot、Gemini に問い合わせず、メモリにある最後の結果だけを返す（HA が5分ごとに読んでも、外の API の回数が増えない）。

```json
{
  "generated_at": "2026-12-14T18:00:00+09:00",
  "auto_control_enabled": true,
  "last_snapshot_at": "2026-12-14T17:58:02+09:00",
  "devices_stale": false,
  "units": [
    {"id": "aircon_living", "name": "リビング", "stale": false, "is_on": true,
     "mode": "heat", "target": 21, "room_temp": 22.4,
     "decision_at": "2026-12-14T17:52:00+09:00", "should_change": false, "written": false,
     "message": "室温が目標に近いため現状を維持します"}
  ],
  "review": {"remaining_today": 40, "month_left_jpy": 790}
}
```

- `message` は判断の `message_ja` を 200 字で切る（HA の state の上限 255 字に収めるため）。
- まだ一度も集めていないときは `last_snapshot_at` を null にし、`units` は空にする。

### 5.2 HA の RESTful センサー（ha-pi-mcp の `config/`）
`rest` の統合で `http://100.64.0.20:8000/api/summary` を 300 秒ごと、タイムアウト 10 秒で読む。エンティティにはすべて `unique_id` を付ける（MCP への公開の設定を画面でできるようにするため）。

| エンティティ | 中身 | recorder |
|---|---|---|
| `binary_sensor.space_comfort_auto_control` | 自動制御のオン・オフ | 記録する |
| `binary_sensor.space_comfort_device_problem` | 機器の状態が取れていない（`devices_stale`）。device_class は problem | 記録する |
| `sensor.space_comfort_living_decision` | リビングの直近の判断の `message`。属性に `decision_at`・`should_change`・`written` | 記録しない |
| `sensor.space_comfort_bedroom_decision` | 寝室の同じもの | 記録しない |
| `sensor.space_comfort_last_snapshot` | `last_snapshot_at`（device_class は timestamp） | 記録しない |

- 判断の文は VM の `decisions.jsonl` に全部残るので、HA には記録しない（ha-pi-mcp 設計 5.3 の除外に足す）。SD に書くのは binary_sensor 2つの変化だけで、1日に数回の見込み。
- VM が止まると、5つとも `unavailable` になる。ha-pi-mcp の監視（設計 7.1）に「`binary_sensor.space_comfort_auto_control` が 30 分 `unavailable`」を足すかは G2' で決める。

### 5.3 Claude から読む
- 5つのエンティティと、エアコン2台の climate、空気清浄機の fan を、ha-pi-mcp の MCP の読み取り用のコネクタに公開する（ha-pi-mcp 設計 4.2 の案A。セットアップ手順 14.9 で公開する機器を決めるときに一緒に決める）。
- 操作用のコネクタにエアコンを出すかは、この設計の範囲外（ha-pi-mcp の 14.9 で決める）。
- 既存の stdio の MCP（`src/mcp/server.py`）は、手元の開発と確認用に残す。本番の VM では動かさない。

## 6. 失敗したときの動き
| 起きること | VM の動き | 見え方 |
|---|---|---|
| HA が止まっている・Tailscale が切れている | 読み取りが失敗し、15 分まではキャッシュ（stale）、その後は機器なしの stale。判断は「現状維持」 | VM の UI と `devices_stale`。HA 自体の停止は ha-pi-mcp の外からの監視（設計 7.2）が知らせる |
| トークンが無効（401） | 同上。ログに「HA のトークンが無効」 | 同上 |
| エンティティ ID が変わった | 起動時の確かめで警告、その機器は stale | 同上 |
| HA は動いているが機器から読めていない | `unavailable` か鮮度切れで stale | HA の画面でも `unavailable` |
| 書き込みの途中で失敗 | そこで止めて False。判断の記録に `written: false` | 判断の記録と UI |
| VM が止まっている | — | HA の 5つのエンティティが `unavailable` |

## 7. HA への移設（案 C）を判断する基準
工程 15 で、1か月ほどの運用の後に次を見て決める。
- VM の停止や Tailscale の切断で、制御が止まった回数と長さ
- Pi の SD への書き込み量と、HA の応答の遅れ（ha-pi-mcp の指標）
- OCI の Always Free の制約（メモリ 1GB、回収の通知）による手間
- 移すなら、コンテナを HA のアプリ（ローカルのアプリのリポジトリ）にし、機器は HA の API で読む（ECHONET Lite を直接使うと HA の統合と UDP 3610 を取り合う）

## 8. ha-pi-mcp に足す変更（G2' の承認後に ha-pi-mcp のリポジトリで反映する）
| 場所 | 足すこと |
|---|---|
| 設計 3.4 のユーザーの表 | `<AIRCON_VM_USER>`（管理者でない、ローカルのみはオフ、MFA 必須、空間コンフォートの VM のトークン用）と、その理由 |
| 設計 3.6 | tailnet の ACL（4章）。VM はタグ付きで HA の 80 番だけ。HA の Tailscale アプリで tailnet への外向きの通信を使う（RESTful センサー）こと |
| 設計 4.5 | VM のトークンの失効の手順（トークンを消す、ユーザーを無効にする） |
| 設計 5.3 | 判断の文のセンサー3つを recorder から除外 |
| 設計 12 章（家の機器） | 空間コンフォートの VM が climate・fan・switch を操作すること（同じ機器を HA の自動化でも動かすときは、どちらが主かを決める） |
| `config/` | 5.2 の `rest` の設定 |
| セットアップ手順 14.9 | 公開するエンティティに 5.3 の分を足す |

## 9. 確かめていないこと（工程 11〜14 で確かめる）
| 項目 | 確かめ方 |
|---|---|
| HA の Tailscale アプリ（既定の `userspace_networking: false`）で、HA の Core から VM の 100.x に届く | アプリの文書から推した【未検証の仮説】。RESTful センサーを足したときに値が入るかで確かめる。届かなければ、要約を VM から HA に送る向きに変える（そのときは管理者の権限が要るので設計をやり直す） |
| ha-pi-mcp の Tailscale アプリの設定が既定のまま（`userspace_networking` を変えていない） | アプリの設定画面をユーザーに見てもらう |
| 管理者でないユーザーのトークンで、climate・fan・switch のサービスが呼べる | 2.1 のソースの読みから推した。工程 14 の dry-run の前に1回ずつ試す |
| state の JSON に `last_reported` がある | HA 2026.12 の `GET /api/states/<id>` の応答で確かめる。無ければ `last_updated` を使う |
| サービスの呼び出しから HA の state への反映の遅れ | 工程 14 で測る。長ければ 3.3 の扱いを見直す |
