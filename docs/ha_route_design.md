# Home Assistant 経由の機器連携と状況の公開（設計書）

プロジェクト: `sharp-aircon-controller`
対象: OCI の VM（`oci-aircon`）で動く本番構成
関係するリポジトリ: `ha-pi-mcp`（自宅の Raspberry Pi の Home Assistant。以下 HA）

---

## 1. 目的と構成
VM は自宅 LAN（192.168.0.0/16）に届かないので、エアコンと空気清浄機を ECHONET Lite で直接読めない。HA は ECHONET Lite の統合（`hems_echonet_lite`）でこの3台を取り込んでいるので、VM は HA の REST API を通して機器を読み書きする。あわせて、VM の状況を HA のエンティティとして出し、Claude は HA の MCP で読む。

```
                         Tailscale（tailnet）
  ┌──────────── OCI VM ─────────────┐          ┌──────────── 自宅 ─────────────────────────┐
  │ sharp-aircon-controller          │  REST    │ HA（Pi、100.64.0.10:80）                │
  │  HomeAssistantClient ────────────┼─────────▶│  climate / fan / switch / sensor           │
  │                                  │(トークン)│        │ ECHONET Lite（LAN）               │
  │  要約の待受 :8001（読み取りだけ）◀┼──────────┤  RESTful センサー（5分ごと）               │
  │  UI と操作の待受 :8000           │          │        ▼                                   │
  └──────────────────────────────────┘          │  エアコン2台・空気清浄機                   │
                                                │  MCP Server ──▶ Claude（Code・claude.ai）  │
                                                └────────────────────────────────────────────┘
```

| 向き | 用途 | 認証 |
|---|---|---|
| VM → HA の 80 番 | 機器の状態の読み取り、操作（サービスの呼び出し） | HA の VM 用ユーザーの長期アクセストークン |
| HA → VM の 8001 番 | VM の状況の読み取り（`GET /api/summary` だけ） | なし。待受を分け、ACL で HA からだけ届くようにする（4章） |
| 人の端末 → VM の 22・8000 番 | SSH、UI と操作 | 今までどおり（tailnet の人の端末からだけ） |
| Claude → HA | 状況と機器の状態の読み取り | ha-pi-mcp の OAuth と MFA（変更なし） |

切り替えは `.env` の `DEVICE_BACKEND`（`echonet`／`homeassistant`、既定は `echonet`）で行う。手元の PC で動かすときは今までどおり ECHONET Lite を直接使う。

この経路では HA の API と ECHONET Lite で性質が違う（止まっているときのモードが見えない、複数の項目を1回で書けない、状態の時刻が HA の報告の時刻）ので、アダプターだけでなく、集約・判断・書き込みのコードも 3.6 の範囲で直す。

## 2. VM 用の HA ユーザーとトークン
| 項目 | 決定 | 理由 |
|---|---|---|
| ユーザー | `<AIRCON_VM_USER>`。管理者にしない | 管理者でなくても、サービスの呼び出しと状態の読み取りはできる（2.1）。管理者にすると、状態の書き込み・イベントの発行・設定の変更までできてしまう |
| 「ローカルネットワークからのみ」 | オフ | VM の要求は Tailscale のアドレス（100.64.0.0/10）から来るが、HA はこれをローカルとみなさない（ha-pi-mcp 設計 3.6）。オンだと要求が拒まれる |
| パスワード | パスワードマネージャーで作る20文字以上の乱数。MFA を付ける | トークンの発行のときに1回ログインするだけ。外からのログインの流れ（ha-pi-mcp 設計 2.1）で試されうるので、ほかの外向きのユーザーと同じ守りにする |
| トークン | 長期アクセストークン1本。名前は `oci-aircon` | 発行はユーザーが HA のプロフィール画面で行い、ローカルの `.env` の `HA_TOKEN` に貼る。AI は値を見ない。VM へは `.env` ごと読まずに送る |
| 置き場所 | VM の `.env`（`HA_URL=http://100.64.0.10`、`HA_TOKEN`） | SwitchBot や Gemini のキーと同じ扱い |
| 失効 | HA のユーザー画面でトークンを消すか、ユーザーを無効にする | 無効にすると、そのユーザーのトークンはすべて拒まれる（ha-pi-mcp 設計 3.4 で確認済みの挙動） |

### 2.1 トークンで何ができるか（漏れたときの範囲）
- REST API の入口（`homeassistant/components/api/__init__.py`）は、管理者でないユーザーのサービスの呼び出しに権限の確認をしていない。状態の書き込み（`POST /api/states`）とイベントの発行（`POST /api/events`）は管理者を求める（2026-12-14 にソースで確認）。サービスごとに別の確認があるかは、そのサービスの実装による。設計では「HA の機器の操作は、ほぼすべてできる」とみなす。
- インターネットからは、ha-pi-mcp のトンネルとエッジの WAF が許可パス（`/api/mcp`、`/api/mcp/assist`、OAuth の経路）以外を塞いでいる（ha-pi-mcp 設計 2.1・2.2）。`/api/services` には届かない。
- ただし、許可パスの `/api/mcp`・`/api/mcp/assist` が、OAuth で得たトークンと同じように長期アクセストークンも受け付けるなら、漏れたトークンでインターネットから MCP のツールを呼べる【未検証の仮説】。管理者でないユーザーでどのツールセットが使えるか（ha-pi-mcp 設計 2.1 の注記では、`/api/mcp/<ツールセット ID>` は assist 以外を管理者に限る）とあわせて、工程 11 で確かめる（9章）。使えた場合の対策は G2' で次から選ぶ。
  - 案 a: 受け入れる。Assist に公開したエンティティの範囲に限られ、ha-pi-mcp の `<MCP_USER>` と同じ範囲になる
  - 案 b: HA のエッジで、`/api/mcp` への要求のうち、長期トークンのもの（OAuth の更新トークンを持たないもの）を区別できるかを調べ、できなければ案 a
- このため、VM が乗っ取られたときと、トークンが漏れたときの範囲は「HA で操作できる家の機器」。IPsec の案（LAN 全体に届く）より狭い。4章の ACL で、VM から届く先は HA の 80 番だけにする。

### 2.2 気づき方
- VM の操作は HA の状態の変化として残り、その変化の `context.user_id` は `<AIRCON_VM_USER>` になる。ログブックにも、呼ばれたサービス（`switch.turn_on` など）とともに残る（2026-12-17 に実機で確認）。
- VM の判断の記録（`data/decisions.jsonl`）と突き合わせれば、VM が出していない操作が `<AIRCON_VM_USER>` の名前で起きたことに気づける。ただし VM が乗っ取られれば、VM の中の記録も信用できない。自動の照合は作らない（範囲外）。

## 3. HA アダプターと、それに合わせる変更
`EchonetClient` と同じメソッド（`get_aircon_state`、`set_aircon_state`、`get_air_purifier_state`、`set_air_purifier_state`）を持つ `HomeAssistantClient`（`src/adapters/homeassistant/client.py`）を作る。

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

- 既存のメソッドは機器を IP で受け取るので、アダプターはレイアウトから IP → `ha_entities` の表を作って引く（呼び出し側を変えないため）。
- 表を作るときに確かめること（違反があれば起動を止める。レイアウトの保存のときは保存を拒む）: `DEVICE_BACKEND=homeassistant` ではエアコンと空気清浄機の `ip_address` が必須で重ならない、`climate`・`fan` のエンティティが機器どうしで重ならない。設定の既定 IP（`SHARP_AIRCON_IP` など）への後戻りはしない（表に無い IP は `ValueError`）。
- 画面（`POST /api/layout`）からは `ha_entities` を変えさせない。今の値と違う指定は拒み、省略されたら今の値を引き継ぐ（新しい機器には付けられない）。UI の待受には認証が無いので、変えられると VM の HA のトークンで任意のエンティティ（暖房器具のプラグなど）を操作させられるため。変えるときは VM の `deploy/secrets/layout.json` を直接直し、再起動する。
- レイアウトを保存したら表を作り直す。
- 戻り値の `ip_address` には、要求された IP を入れる。
- 同じエンティティ ID が別の機器に付け直されたことは、この表では見分けられない。HA のエンティティの名前を変えるときは、このレイアウトも同時に直す（ha-pi-mcp 側の運用の決まりにする。8章）。

### 3.2 必須のエンティティと補助のエンティティ
- 必須は `climate`（エアコン）と `fan`（空気清浄機）だけ。これが読めなければ、その機器の読み取りは失敗（例外）にする。
- ほかの補助のエンティティ（外気温、プラズマクラスター、空清のセンサー類）が読めない（404、`unavailable`、`unknown`、数値でない）ときは、その値だけを None にして警告をログに出す。補助のエンティティの障害で、機器全体を stale にしない（stale になると停止もできなくなるため）。

### 3.3 鮮度
- HA から今読めて、状態が `unavailable`・`unknown` でなければ、今の値とみなす。`timestamp`（測定の時刻）には、アダプターが読み取りを始めた時刻を入れる（ECHONET Lite のアダプターと同じ扱い）。集約はこの時刻を、キャッシュの 15 分（`MAX_AGE`）の起点にする。
- `last_reported`・`last_updated` の古さでは判定しない。家の HA の統合（HEMS Echonet Lite、ドメイン `echonet_lite`、v0.10.0）は、値が変わった項目のエンティティだけを書き、同じ値を報告し直さないため。実機で、動いている空気清浄機の `fan` の `last_reported` が約 11 時間前、室温の変わらないエアコンの `climate` が 10 分以上前だった（2026-12-15）。古さで判定すると、室温が安定しているときほど stale になって制御が止まる。
- 機器と通信できないことは、統合が `unavailable` で知らせる。統合の下の pyhems 0.10.0 は、電力などを 10 秒ごと、ほかを 60 秒ごとに問い合わせ、応答が 60 秒無ければ1回でその機器の全エンティティを `unavailable` にする（ソースで確認: `pyhems/poller.py` の `_run_cycle`、`device_manager.py` の `record_poll_failure`、統合の `entity.py` の `available`）。切れてから約 70 秒で読み取りの失敗になる見込み。実機での確かめは工程 14（9章）。
- 残る穴: HA は動いているのに統合の問い合わせだけが止まると、値が凍ったまま読める。書き込みの読み戻しも、凍った値が要求と同じなら確かめたことになり、停止前のモードにも凍った値が残る。受け入れる: 室温は SwitchBot からも別の経路で読み、変更は1回 ±1℃ と安全範囲に限られるため。統合を更新するとき・替えるときは、`unavailable` にする動きが変わっていないかを確かめる。

### 3.4 エアコンの読み取り
`GET /api/states/<entity_id>` で読む。タイムアウトは 5 秒。401 は「トークンが無効」と分かる文言でログに出す（直すのは人）。

必須のエンティティ（3.2）の読み取りが時間切れか通信の失敗になったら、警告をログに出し、5 秒待って1回だけやり直す（空気清浄機も同じ）。短い詰まりで1周期まるごと stale と `space_comfort_problem` になるのを避けるため。キャッシュは 15 分で切れ、周期は 30 分以上なので、次の周期の助けにはならない。HA が答えたとき（4xx・5xx・`unavailable`）、補助のエンティティ、起動時の確かめ、空気清浄機の風量を送る前の確かめ、送った後の読み戻し（3.7 で繰り返し読む）ではやり直さない。各回が約 5 秒で時間切れになる場合、失敗と決まるまで約 15 秒かかる。その間は制御のロックを持つので、手動の停止も最大で約 10 秒長く待つ。受け入れる: HA に届かない間だけのことで、停止の指示も同じ経路を通るため。

| `AirconState` | HA | 変換 |
|---|---|---|
| `is_on` | climate の state | `off` なら False、`auto`・`cool`・`heat`・`dry`・`fan_only` なら True、ほか（`unavailable`・`unknown`）は読み取りの失敗 |
| `operation_mode` | climate の state | 運転中は `auto`・`cool`・`heat`・`dry` をそのまま、`fan_only` → `fan`。停止中は 3.5 の「最後のモード」 |
| `mode_known` | — | 新しい項目。停止中で最後のモードが分からないときだけ False（3.5） |
| `target_temperature` | 属性 `temperature` | そのまま（自動運転で null なら None）。0〜50 の外なら None |
| `air_volume` | 属性 `fan_mode` | `auto` → `auto`、`level_1` → `silent`、`level_2` → `low`、`level_3`・`level_4` → `med`、`level_5`〜`level_8` → `high`（今の `VOLUME_LEVELS` と同じ）。ほかは `auto` |
| `air_direction` | — | 常に None（SHARP の機種は上下風向 A4 を返さず、HA にも無い。今の実機の値と同じ） |
| `internal_temperature` | 属性 `current_temperature` | 数値でなければ読み取りの失敗 |
| `outdoor_temperature` | 補助 `outdoor_temperature` | 3.2 のとおり None になりうる |
| `plasmacluster` | 補助 `plasmacluster` | `on` → True、`off` → False、ほかは None |
| `timestamp` | 読み取りを始めた時刻 | 3.3 |

HA の設定温度（`temperature`）は小数でありうる。送る温度は、安全装置を通した後の1か所で整数にする。
- cool・heat への切り替え: 新しいモードの値なので、四捨五入して安全な範囲の中の整数にする。
- 今の設定温度が分からない（None・有限でない）: 切り替えでなければ温度を変えない（±1℃ を確かめられないため）。
- 今の設定温度が安全な範囲の外: 今の値から 1℃ 以内で範囲に入れる整数があればそれ、無ければ範囲の端（範囲に戻すことを優先）。
- それ以外: 指示の向きに今の値から 1℃ 以内の整数を1つ選び、変えないほうが指示に近い（同じ）なら変えない。

### 3.5 停止中のモード（冬の季節ガードを保つ）
ECHONET Lite では停止中も最後のモード（B0）が読めた。冬の季節ガード（`scheduler.py` の、停止前のモードが冷房・除湿ならモード指定なしの起動を拒む規則）と、暖かい部屋で暖房を入れない規則は、これに頼っている。HA は停止中のモードを出さないので、次のようにする。

- アダプターは、運転中に読んだモードを機器ごとに覚え、`data/ha_last_modes.json` に書く（変わったときだけ。VM の再起動でも失わないため）。停止中は、覚えたモードを `operation_mode` に入れる。
- 覚えたモードが無い（VM で初めて動かしたときに停止していた）ときは、`operation_mode="other"`・`mode_known=False` にする。
- 起動の書き込みは、HA の `climate.turn_on`（どのモードで起動するかを HA と機器に任せる）を使わない。必ず `climate.set_hvac_mode` でモードを指定する。モードの指定が無い起動（`power="on"` だけ）は、覚えたモードがあればそのモードを指定して起動する（季節ガードは、そのモードを前提に判定済み）。覚えたモードが無ければ `ValueError`（「停止前のモードが分からないため、モードを指定して起動してください」）にする。
- `mode_known=False` のときの判断側の扱い（3.6 で直す）: AI への入力では `operation_mode` を `unknown` として渡し、プロンプトに「停止前のモードが分からない。起動するときは必ずモードを指定する」と足す。季節ガードでは「冷房・除湿かもしれない」とみなし、寒い季節のモード指定なしの起動を拒む。安全装置の温度範囲は、指定されたモードで決める（指定が無ければ温度を変えない）。

### 3.6 エアコンの書き込みと、部分成功の扱い
送る前に引数をすべて検証し（値の範囲、エンティティの有無）、1つでも不正なら何も送らずに `ValueError` にする。そのあと次の順に `POST /api/services/<domain>/<service>` を呼ぶ。

| 引数 | サービス | 値 |
|---|---|---|
| `power="off"` | `climate.turn_off` | `mode`・`temp`・`volume`・`direction` があれば、送らずに捨てたことを結果に入れる（今の scheduler も off と一緒に送らない）。`plasmacluster` は送る（今の scheduler は停止と一緒に送るため） |
| `mode`、または `power="on"` | `climate.set_hvac_mode` | 3.5。`fan` → `fan_only`。`other` は `ValueError` |
| `temp` | `climate.set_temperature` | 0〜50 の整数だけ（今と同じ検証） |
| `volume` | `climate.set_fan_mode` | `auto` → `auto`、`silent` → `level_1`、`low` → `level_2`、`med` → `level_3`、`high` → `level_5`（今の書き込みの代表値と同じ） |
| `direction` | — | 書かずに、捨てたことを結果に入れる（判断側は `air_direction` が None の機種に風向を出さないので、通常は来ない） |
| `plasmacluster` | `switch.turn_on`／`switch.turn_off` | 補助のエンティティが無ければ、送らずに捨てたことを結果に入れる |

結果は bool でなく、次の `WriteResult` で返す（`EchonetClient` も同じ形に合わせる。ECHONET Lite のエアコンは1回の要求で全部を書くので、全部成功か全部失敗のどちらか。空気清浄機は風量・加湿・モードを別々の要求で送るので、通った項目を applied、拒まれた項目を failed、その後ろを dropped にする）。

| 項目 | 中身 |
|---|---|
| `applied` | HTTP 200 が返った項目 |
| `failed` | 届いていないと言える項目: 接続できなかった、送る前に止めた、HA が 4xx（401・400・404 など、処理の前に拒むもの）を返した |
| `unknown` | 届いたか分からない項目: タイムアウト、送った後の切断、5xx（HA の中で処理の途中に失敗した可能性がある） |
| `dropped` | 送らずに捨てた項目と理由（検証で捨てた、自動制御が途中でオフになった、など） |
| `confirmed` | 3.7 の読み戻しで、機器の状態が要求どおりになったか（True／False／None＝確かめていない） |

- 1つが `failed` か `unknown` になったら、そこで止める。残りは `dropped`（理由は「前の項目の失敗」）。再試行は、`failed` のうち接続できなかったものだけ1回。
- 自動制御の書き込みでは、各 POST の直前に、scheduler の継続の条件（`auto_control_enabled` と `auto_control_generation`。今は機器ごとの書き込みの前に確かめている `still_ok`）を確かめる。オフにされていたら、残りを `dropped`（理由は「自動制御が停止された」）にして返す。アダプターは `still_ok` を引数で受け取る。

結果の分類は、次の1か所（`src/core/write_result.py` の関数）で決め、自動制御・手動の操作・判断の記録・要約で同じものを使う。

| 条件（上から順に当てはめる） | `outcome` | 判断の記録の `written` | 要約の問題の判定 |
|---|---|---|---|
| `applied`・`unknown` が空で、`failed` がある | `failed` | `false` | 問題 |
| `applied`・`unknown` が空で、`failed` も無い（すべて `dropped` か、送るものが無い） | `no_change`（自動制御の停止で捨てたなら `skipped`） | `false` | 問題なし |
| `unknown` がある | `unknown` | `"unknown"` | 問題 |
| `applied` があり、`failed` がある（その後ろの項目は「前の項目の失敗」で `dropped`） | `partial` | `"partial"` | 問題 |
| `applied` があり、`confirmed` が False（自動制御の停止で捨てた項目があってもよい） | `unconfirmed` | `true` | 問題 |
| `applied` があり、自動制御の停止で捨てた項目がある（`confirmed` が True か None） | `interrupted` | `"partial"` | 問題なし（人が止めたため） |
| `applied` だけ（`confirmed` が True か None） | `written` | `true` | 問題なし |

この表の「`dropped`」は、送る前の検証で捨てた項目（3.6 の表の `direction` など、要求そのものに含まれていたが送らない項目）を含まない。それらは結果の分類に影響しない（`written` の行に当てはまる）。分類に影響するのは「前の項目の失敗」と「自動制御の停止」で捨てた項目だけ。

- 待ちの時刻: 通常の変更の時刻は `applied ∪ unknown` が空でないときに記録する。モード変更の時刻は、その中に電源かモードの項目があるときだけ記録する（今の scheduler と同じ区別）。空清は今までどおり別のキーで記録する。どちらかを記録したら、状態のキャッシュを捨てて次の読み取りを新しくする。
- 判断の記録には `applied`・`failed`・`unknown`・`dropped` も残す。
- エアコンの書き込みが通った後に空気清浄機の書き込みが例外で終わった場合も、エアコンの結果を記録に残す（今は例外で記録が抜ける。変更前からある問題を、この機会に直す）。
- 手動の操作（Web・MCP・CLI）も同じ関数で判定し、`outcome` と `failed`・`unknown`・`dropped`・`confirmed` を応答に入れて利用者に見せる。待ちの時刻とキャッシュの破棄も自動制御と同じ。`WriteResult` を bool として評価させない（`__bool__` で `TypeError` を出し、`if ok:` のままの古い呼び出しが試験で落ちるようにする）。
- 手動で、停止中の機器に `mode` だけを指定したときは、起動しない（`climate.set_hvac_mode` は起動を伴うため、送らずに `ValueError`「停止中です。起動するときは電源オンも指定してください」）。起動するには `power="on"` を明示する。ECHONET Lite で停止中にモードだけを書き換えられた今の挙動とは違うので、UI と MCP の説明にも書く。

### 3.7 書き込みの読み戻し
- 起動・停止・モードの変更を送ったときは、送った後に 5 秒おきに最大 6 回（各回の読み取りのタイムアウトは 5 秒。HA の応答が遅いと全体で 1 分を超えうる。その間は制御のロックを持つので、UI の状態の取得と手動の操作は待たされる）、必須のエンティティを読み、state が要求どおりになったかで `confirmed` を決める。30 秒たっても変わらなければ `confirmed=False` として警告を出し、判断の記録に残す（次の周期の判断は、読み直した実際の状態から行う）。
- 温度・風量・プラズマクラスターだけの変更は読み戻さない（`confirmed=None`）。次の周期（`AUTO_TUNE_INTERVAL_MINUTES`。本番は 30 分）で読み直す。
- HTTP 200 は「HA が受け付けた」ことで、機器に届いたことまでは意味しない。

### 3.8 空気清浄機
| 項目 | HA | 変換 |
|---|---|---|
| `is_on` | fan の state | `on` → True、`off` → False、ほか（`unavailable`・`unknown`）は読み取りの失敗 |
| `air_volume` | fan の `preset_mode`・`percentage` | preset が `auto` なら `auto`。ほかは percentage ÷ 12.5 を四捨五入して段階（1〜8）にし、1 → `silent`、2 → `low`、3・4 → `med`、5〜8 → `high`（今の `VOLUME_LEVELS` と同じ）。percentage が null・0・範囲外なら `auto` |
| `temperature`・`humidity`・`pm25` | 補助の各センサー | 数値でなければ None。湿度は 0〜100 の外なら None |
| `air_quality` | 補助 `air_pollution` | `on` → `dirty`、`off` → `clean`、ほかは None（新しく None を許す。判断側は None を「分からない」として扱う） |
| `illuminance` | 補助 `illuminance` | `on` → `bright`、`off` → `dark`、ほかは None |
| `humidifying` | — | 常に None（HA の統合が SHARP 独自の F3 を出さない） |
| `timestamp` | 読み取りを始めた時刻 | 3.3 |

書き込み:
- `volume="auto"`: 運転中なら `fan.set_preset_mode`（`auto`）、停止中なら `fan.turn_on`（`preset_mode: auto`）。
- `low`／`med`／`high`: 運転中なら `fan.set_percentage`、停止中なら `fan.turn_on`（`percentage`）。値は段階 2・3・5 の 25・37.5・62.5。小数を受け付けるか、読み戻した percentage が同じ段階になるかは工程 12 の実機の確認に入れる（9章）。
- `silent` は書き込みの値に無い（今と同じ）。
- `humidification` と `mode`（SHARP 独自の F3）は HA 経由では使えないので `ValueError`（「HA 経由では加湿とモードの切り替えはできません」）。自動制御はこの2つを出さない（出すのは手動の CLI・MCP・Web だけ）ので、自動運転には影響しない。

### 3.9 停止の手段
- 状態が stale のとき、今は手動の操作をすべて拒む（`interface_service.py`）。しかも手動の操作は、対象の機器を選ぶ前に全センサーの集約（`collect_snapshot`）を行い、温度・湿度の測定値が1つも無いと例外で止まる。HA 経由では依存先が増えるので、手動の操作のうち「停止だけ」（`power="off"` のみの要求）は別の経路にする: 集約をせず、レイアウトから対象の機器を一意に決め（決まらなければ拒む）、アダプターに直接送る。stale でも、センサーが全滅していても送る。停止は季節や温度によらず安全側の操作であるため。
- HA か Tailscale が止まって VM から操作できないときは、HA の画面（LAN か、Tailscale の人の端末から）か、エアコンのリモコンで止める。VM の自動制御を止めるには、VM の UI か `POST /api/ai/control` で自動制御をオフにする。手順書（`docs/cloud_deployment_guide.md`）の運用の表に書く。

### 3.10 そのほか
- `discover_devices` は HA 経由では使わない（`NotImplementedError`）。機器の発見は HA が行う。
- 起動時に、設定にあるエンティティがすべて HA にあるかを1回確かめ、無いものを警告に出す（必須のエンティティが無いときも起動は止めない。その機器は読み取りの失敗として stale になる）。
- HTTP は既に依存にある `httpx` を使う。新しい依存は足さない。
- モックモードは今のまま（`EchonetClient(mock_mode=True)`）。

## 4. Tailscale ACL
今の tailnet のポリシーは既定の「全許可」（2026-12-14、手元の端末に配られたパケットフィルタで確認）。Tailscale の規則は足し算で、狭い規則を足しても広い規則は打ち消せない。そこで、全許可の規則を次の規則に**置き換える**。HA と VM にはタグを付け、人の端末（タグの無い端末）と分ける。

| 送り元 | 宛先 | ポート | 用途 |
|---|---|---|---|
| 人の端末（`autogroup:member`） | 人の端末（`autogroup:member`） | すべて | 今までどおりの端末どうしの通信 |
| 人の端末 | `tag:home-assistant` | tcp:80、tcp:22 | HA の UI（ha-pi-mcp 設計 3.6）と、Terminal & SSH アプリ（使っていれば） |
| 人の端末 | `tag:aircon-vm` | tcp:22、tcp:8000 | VM の SSH、UI と操作 |
| 人の端末 | `autogroup:internet` | すべて | 出口ノードの利用（使っていれば） |
| `tag:aircon-vm` | `tag:home-assistant` | tcp:80 | 機器の読み書き |
| `tag:home-assistant` | `tag:aircon-vm` | tcp:8001 | 要約の読み取り |

- HA にタグを付けるのは、HA から VM への規則を HA だけにするため（HA が人の端末のままだと、人の端末からの規則と区別できず、HA が VM の 8000 番にも届く）。HA へのタグの付け方（Tailscale アプリの設定かログインのし直し）は、工程 11 で ha-pi-mcp の手順に足す。
- `tagOwners` に2つのタグを書き、付けられるのは tailnet の管理者（`autogroup:admin`）だけにする。タグを付けられる人は、そのタグの通信の権限をほかの端末に与えられるため。
- 鍵の期限: タグを付けてログインし直した端末は鍵の期限が無効になるが、管理画面でタグを付けただけでは今の期限のまま。工程 11 で HA と VM の鍵の期限を管理画面で確かめ、有効なら無効にする（ha-pi-mcp 設計 3.6 の「鍵の期限を無効にする」と合わせる）。
- SSH: VM への SSH は今、公開 IP（203.0.113.10）の 22 番への OpenSSH で、Tailscale SSH は使っていない（2026-12-14、`~/.ssh/config` で確認）。そのため VM にタグを付けても SSH は切れない。tailnet の 22 番の規則は、OCI のセキュリティリストで 22 番を閉じるときの予備。Tailscale SSH に替えるときは、タグ付きの VM を宛先にした `ssh` の規則を足す（既定の `autogroup:self` はタグ付きの端末を含まない）。
- 今のポリシーにある `acls` と `grants` を両方見て、全許可（`*` → `*`）をすべて消す。`ssh` の項目などは残す。今のポリシーの写しと差分は G2' の後にユーザーに見せ、反映はユーザーが管理画面で行う。
- ポリシーの `tests` に、次を許可と拒否の両方で書き、反映の前に管理画面の検証を通す: VM → HA:80 は許可、VM → HA:22・人の端末・出口ノードは拒否、HA → VM:8001 は許可、HA → VM:8000 は拒否、人の端末 → VM:22・8000 は許可。
- 出口ノードが広告している 192.168.0.0/16 への経路は、VM では `--accept-routes=false` なので使われない。ポリシーでも VM からの送り先に入れない。
- OCI のセキュリティリストの UDP 500・4500（IPsec 用）は要らなくなるので閉じる。22/tcp だけが残る。
- 既存の tailnet の端末の中に、ほかの用途で全許可に頼っているものがないか（Proxmox や Pi-hole など、今は止まっている端末を含む）を、置き換える前に管理画面の端末一覧で確かめる。

## 5. 状況の公開
### 5.1 判断の結果の持ち方（scheduler の変更）
要約に出すため、scheduler は機器ごとに次の最後の値をメモリに持つ。判断の途中の例外の経路でも更新する。

| 項目 | 中身 |
|---|---|
| `read_at`・`read_ok` | 最後に読み取りを試みた時刻と、読めたか（stale でないか） |
| `decided_at`・`outcome` | 最後の判断の時刻と結果（3.6 の表の `outcome`。判断の途中の例外は `error`） |
| `message` | 判断の `user_message_ja`（`AIControlDecision` の属性。空なら `reasoning`）を 200 字で切ったもの |
| `problem` | 3.6 の表の「要約の問題の判定」。読み取りの失敗、判断の例外（`error`）も問題とする |

### 5.2 要約の待受（`:8001`、`GET /api/summary`）
- UI と操作の待受（8000）とは別の FastAPI アプリにし、`GET /api/summary` だけを持たせる。同じプロセスの中で、scheduler のメモリを読む。
- 機器や SwitchBot、Gemini に問い合わせない（HA が5分ごとに読んでも、外の API の回数が増えない）。

```json
{
  "generated_at": "2026-12-14T18:00:00+09:00",
  "auto_control_enabled": true,
  "loop_alive": true,
  "units": [
    {"id": "aircon_living", "name": "リビング", "read_at": "2026-12-14T17:58:02+09:00", "read_ok": true,
     "is_on": true, "mode": "heat", "target": 21, "room_temp": 22.4,
     "decided_at": "2026-12-14T17:52:00+09:00", "outcome": "no_change", "problem": false,
     "message": "室温が目標に近いため現状を維持します"}
  ],
  "review": {"remaining_today": 40, "month_left_jpy": 790}
}
```
- `room_temp` は自動制御の周期の読み取り（居住域の温度）で更新する。UI の状態の取得からの読み取りでは、前の値を上書きしない（エアコンの吸い込みの温度で揺れないため）。そのため `read_at` より古いことがある。

- `loop_alive` は、自動制御の周期が最後に回った時刻が、周期（`AUTO_TUNE_INTERVAL_MINUTES`）の2倍より新しいか。自動制御のオン・オフで記録する時刻が分かれるので、自動制御の周期と読み取りだけの周期の、新しいほうで判定する（切り替えた直後に誤って false にならないため）。HTTP は動いているのに周期だけが止まった状態を見分けるため。
- まだ一度も読んでいない機器は `read_at` を null にする。

### 5.3 HA の RESTful センサー（ha-pi-mcp の `config/`）
`rest` の統合で `http://100.64.0.20:8001/api/summary` を 300 秒ごと、タイムアウト 10 秒で読む。エンティティにはすべて `unique_id` を付ける（MCP への公開の設定を画面でできるようにするため）。

| エンティティ | 中身 | recorder |
|---|---|---|
| `binary_sensor.space_comfort_auto_control` | 自動制御のオン・オフ | 記録する |
| `binary_sensor.space_comfort_problem` | 問題がある（device_class は problem）。`loop_alive` が false、機器が無い、どれかの機器の `read_ok` が false、どれかの機器の `problem` が true なら on。読み取りの古さは HA 側では見ない（周期が 30〜60 分で変わり、HA 側で時間を決めると誤報になるため。止まりは `loop_alive` で分かる） | 記録する |
| `sensor.space_comfort_living_decision` | リビングの直近の判断の `message`。属性に `decided_at`・`outcome`・`read_at` | 記録しない |
| `sensor.space_comfort_bedroom_decision` | 寝室の同じもの | 記録しない |
| `sensor.space_comfort_generated_at` | `generated_at`（device_class は timestamp） | 記録しない |

- recorder から除外するのは上の3つ（判断2つと `generated_at`）。判断の文は VM の `decisions.jsonl` に全部残る（ha-pi-mcp 設計 5.3 の除外に、この entity_id を足す）。
- SD への書き込みが増えるのは、主に記録する binary_sensor 2つの変化と、VM の操作でエアコン・空清の状態が変わったときの記録（今の手動の操作と同じ種類のもの）。VM や回線が止まっている間は、`rest` の取得の失敗がログに出る。どれだけ増えるかは工程 13 で、ha-pi-mcp の書き込みの指標（設計 5.7）で1週間比べる。
- VM が止まると、5つとも `unavailable` になる。ha-pi-mcp の監視（設計 7.1）に「`binary_sensor.space_comfort_problem` が on か `unavailable` のまま 30 分」の通知を足した（2026-12-17 ユーザーの決定。`binary_sensor.space_comfort_alert`。日中だけ送る）。
- つながりが戻っても、`space_comfort_problem` は次の自動制御の周期まで on のまま残る（要約は最後の周期の読み取りを出すため。周期は 30〜60 分）。

### 5.4 Claude から読む
- 5つのエンティティと、エアコン2台の climate、空気清浄機の fan を、ha-pi-mcp の MCP の読み取り用のコネクタに公開する（ha-pi-mcp 設計 4.2 の案A。セットアップ手順 14.9 で公開する機器を決めるときに一緒に決める）。
- 操作用のコネクタにエアコンを出すかは、この設計の範囲外（ha-pi-mcp の 14.9 で決める）。
- 既存の stdio の MCP（`src/mcp/server.py`）は、手元の開発と確認用に残す。本番の VM では動かさない。

## 6. 失敗したときの動き
| 起きること | VM の動き | 見え方 |
|---|---|---|
| HA が止まっている・Tailscale が切れている | 読み取りが1回のやり直し（3.4）の後も失敗し、15 分まではキャッシュ（stale）、その後は機器なしの stale。判断は「現状維持」。停止は HA の画面かリモコンで（3.9） | VM の UI。HA 自体の停止は ha-pi-mcp の外からの監視（設計 7.2）が知らせる |
| トークンが無効（401） | やり直さず、ほかは同上。ログに「HA のトークンが無効」 | VM の UI、`space_comfort_problem` |
| 必須のエンティティの ID が変わった | 起動時の確かめで警告、その機器は stale | 同上 |
| 補助のエンティティの ID が変わった | その値だけ None、警告。制御は続く | ログ |
| HA は動いているが機器から読めていない | `unavailable` になり stale（3.3） | HA の画面でも `unavailable` |
| 書き込みの途中で失敗・タイムアウト | そこで止める。届いた項目があれば待ちの時刻を記録し、次の読み取りを新しくする（3.6） | 判断の記録の `written`、`space_comfort_problem` |
| 書き込みが受け付けられたのに状態が変わらない | `confirmed=False` を記録し、次の周期は実際の状態から判断（3.7） | 判断の記録 |
| VM が止まっている | — | HA の 5つのエンティティが `unavailable` |
| VM は動いているが周期が止まった | — | `loop_alive=false` で `space_comfort_problem` が on |
| VM の時計がずれている | 就寝時間帯・変更の間隔・季節の判定がずれる | VM で時刻同期が動いていることを配備のときに確かめる（`timedatectl` の `System clock synchronized`） |

## 7. HA への移設（案 C）を判断する基準
工程 15 で、1か月ほどの運用の後に次を見て決める。
- VM の停止や Tailscale の切断で、制御が止まった回数と長さ
- Pi の SD への書き込み量と、HA の応答の遅れ（ha-pi-mcp の指標）
- OCI の Always Free の制約（メモリ 1GB、回収の通知）による手間
- 移すなら、コンテナを HA のアプリ（ローカルのアプリのリポジトリ）にし、機器は HA の API で読む（ECHONET Lite を直接使うと HA の統合と UDP 3610 を取り合う）。トークンと Tailscale の経路は要らなくなる

## 8. ha-pi-mcp に足す変更（G2' の承認後に ha-pi-mcp のリポジトリで反映する）
| 場所 | 足すこと |
|---|---|
| 設計 3.4 のユーザーの表 | `<AIRCON_VM_USER>`（管理者でない、ローカルのみはオフ、MFA 必須、空間コンフォートの VM のトークン用）と、その理由 |
| 設計 2.1 | 2.1 の未検証の項目（長期トークンで `/api/mcp` が使えるか）の結果と、選んだ対策 |
| 設計 3.6 | tailnet の ACL（4章）。HA に `tag:home-assistant` を付けること。HA の Tailscale アプリで tailnet への外向きの通信を使う（RESTful センサー）こと |
| 設計 4.5 | VM のトークンの失効の手順（トークンを消す、ユーザーを無効にする） |
| 設計 5.3 | 5.3 の3つのエンティティを recorder から除外 |
| 設計 7.1 | 5.3 の監視の通知 |
| 設計 12 章（家の機器） | 空間コンフォートの VM が climate・fan・switch を操作すること。同じ機器を HA の自動化でも動かすときは、どちらが主かを決める。エアコン・空清のエンティティの名前を変えるときは、空間コンフォートのレイアウトも同時に直すこと |
| `config/` | 5.3 の `rest` の設定 |
| セットアップ手順 14.9 | 公開するエンティティに 5.4 の分を足す |

## 9. 確かめること（受け入れの条件）と結果
工程 14 と 13 の結果は、表の後の 9.1 に書く。

| 工程 | 項目 | 合格の条件 |
|---|---|---|
| 11 | HA の Tailscale アプリ（既定の `userspace_networking: false`）で、HA の Core から VM の 100.x:8001 に届く。ha-pi-mcp でこの設定を変えていない | RESTful センサーに値が入る。届かなければ、要約を VM から HA に送る向きに変える（管理者の権限が要るので設計をやり直す） |
| 11 | ACL の反映後の実際の到達範囲 | 4章の `tests` が通り、VM から HA の 80 番以外・人の端末に届かず、人の端末から VM の SSH・UI と HA の UI に届く |
| 11 | タグの所有者と鍵の期限 | `tagOwners` が管理者だけ、HA と VM の鍵の期限が無効 |
| 11 | VM 用トークンで、インターネットから `/api/mcp`・`/api/mcp/assist` を使えるか、使えるならどのツールか | 結果を ha-pi-mcp 設計 2.1 に書き、2.1 の案 a・b を決める |
| 12 | 管理者でないユーザーのトークンで、climate・fan・switch の各サービスが呼べる | 3.6・3.8 のサービスがすべて 200 |
| 12 | 値が何時間も変わらない機器を読んでも stale にならない | 2026-12-15 に、`last_reported` は値が変わらないと進まないと分かり、判定を 3.3 の形に変えた。配備の前の読み取り（`vm_deploy.sh check`）で3台とも stale でないこと |
| 12 | 空清の全8段階・auto・停止中からの風量指定 | 書き込みの後の読み戻しが意図した段階になり、停止中からの指定で起動する。37.5・62.5 を受け付ける |
| 14 | HA を動かしたまま、機器だけを切る（機器の電源プラグか Wi-Fi） | 約 70 秒で HA のエンティティが `unavailable` になり、次の読み取りで stale になる。自動制御が古い値で書き込まない |
| 14 | 冬に、停止前が冷房・除湿・暖房の機器と、停止前のモードが分からない機器に、モード指定なしの起動を出す。暖かい部屋で暖房の起動を出す | 冷房・除湿で起動しない。分からないときは起動しない。暖かい部屋では暖房を入れない |
| 14 | モードの変更が通った後に温度の変更が失敗する、タイムアウトする、HA が 5xx を返す、2つの POST の間で自動制御をオフにする | 判断の記録で `partial`・`unknown`・`interrupted`（1つも送る前に止めたときは `skipped`）が分かり、待ちの時刻が 3.6 の区別どおりに記録され、続けて誤った操作をしない。オフにした後の項目は送られない |
| 14 | 手動の操作で、部分成功・タイムアウト・読み戻しの不一致を起こす。停止中の機器にモードだけを指定する | 応答に `outcome` と項目が出る。モードだけの指定では起動しない |
| 14 | 補助のエンティティだけが 404 になる、必須のエンティティの名前が変わる、温度・湿度の測定値がすべて無い | 補助の障害では制御が続く。どの場合も手動の停止は届く。必須の名前の変更では stale になり、別の機器に送らない |
| 14 | 空清の読み取りが失敗し続ける | キャッシュから戻した温度が、最後に読めた時刻から 15 分で使われなくなる |
| 14 | サービスの呼び出しから HA の state への反映の遅れ | 30 秒以内。超えるなら 3.7 を見直す |
| 14 | HA・VM・Tailscale をそれぞれ止めて戻す | 止まったことが `space_comfort_problem` か外からの監視で分かり、戻った後に古い判断を実行しない |
| 14 | VM の操作が HA にどう記録されるか（`context.user_id`、ログブック） | 2.2 の見込みを確かめ、違えば 2.2 を直す |
| 14 | 要約の待受は動いていて周期だけが止まった状態 | `space_comfort_problem` が on になる |
| 13 | 通常時と障害の続く時の負荷 | HA の応答の時間、HTTP の回数、DB・ログ・SD の書き込みの量を記録し、ha-pi-mcp の指標に収まる |

### 9.1 工程 14・13 の結果（2026-12-17）
「自動試験」は `tests/` の試験で条件を満たすことを確かめ、実機では起こしていないもの。

| 項目 | 結果 |
|---|---|
| 機器だけを切る | 実機は未実施。読めない機器が stale になり操作しないことは自動試験で確認（`test_unavailable_goes_stale`） |
| 停止中からの起動の条件 | 自動試験で確認（`test_winter`、`tests/test_season.py` の暖かい部屋の試験） |
| 自動制御の途中の失敗・中断 | 自動試験で確認（`test_partial`、`test_manual_times`、`test_stop_restart_between_posts`、`test_interrupted_without_review`） |
| 手動の操作の部分成功・不一致 | 自動試験で確認（`test_web_response`、`test_retry_and_interrupt`、`test_manual_stop`）。寝室のプラズマクラスターの切り替えと戻しは実機で確認 |
| 補助・必須のエンティティの障害 | 自動試験で確認（`test_freshness`、`test_missing_entities`、`test_manual_stop`） |
| 空清の読み取りの失敗が続く | 自動試験で確認（`test_unavailable_goes_stale`） |
| HA の state への反映の遅れ | 実機で約 2 秒（プラズマクラスターの切り替え） |
| HA・VM・Tailscale の停止と復帰 | 実機で確認。HA の再起動の後は自動で復帰した。VM のコンテナと Tailscale の停止では、HA の5つのエンティティが次の取得で `unavailable` になった。Tailscale の停止中の判断は2台とも stale・操作なし、復帰の後の最初の判断も操作なし |
| VM の操作の記録 | 実機で確認（2.2） |
| 周期だけが止まった状態 | 要約の `loop_alive` が false になることを自動試験で確認（`test_summary`、`test_summary_loop_alive_uses_newer_of_cycle_and_read_cycle`）。HA 側で on になることは、センサーのテンプレートの式による |
| 停止の通知（5.3） | 実機で確認。`unavailable` になってから 30 分でスマホに届いた |
| 負荷 | 未実施。切り替え前の値を残してあり、2026-12-24 以降に1週間分を比べる |
