# クラウド常時稼働ガイド（OCI Always Free ＋ ヤマハ RTX の IPsec）

プロジェクト: `sharp-aircon-controller`  
版数: 2.0.0（2026-11-01 実構成に合わせて改訂。1.0.0 は Tailscale サブネットルーター前提）

---

## 1. 全体構成

自宅の PC を切っても、OCI の無料 VM が室温・湿度を監視し、エアコンを自動運転し続ける。VM と自宅 LAN は、自宅のヤマハ RTX と VM の間の **IPsec（IKEv2）** で直結し、VM から自宅のエアコンへ ECHONET Lite（UDP 3610）を送る。Web UI は VM の **Tailscale** 経由でだけ見る（インターネットには公開しない）。

```
[ OCI VM（Ubuntu 24.04、固定の公開 IP）]
  ・Docker: Web UI と自動運転を 1 プロセスで常駐（restart: always）
  ・strongSwan: 自宅の RTX からの IPsec を受ける（VM の私設 IP /32 ⇔ 192.168.0.0/16）
  ・Tailscale: Web UI の閲覧用（自宅の DNS・経路は受け取らない）
        │ IPsec（RTX から VM の固定 IP へ接続するので、自宅の IP が変わってもよい）
        ▼
[ 自宅 LAN 192.168.0.0/16 ]
  ・ヤマハ RTX830（IPsec の相手）
  ・SHARP エアコン 2 台、空気清浄機 1 台（ECHONET Lite）
  ・SwitchBot Hub 2 ×2（温湿度。クラウド API 経由で読む）
```

Tailscale のサブネットルーター（自宅の常時稼働機で `--advertise-routes`）でも同じことができる。常時稼働機がある場合の別案として、2.4 節の IPsec の代わりに使ってよい。

---

## 2. 構築手順

### 2.1 OCI のネットワークと VM（`deploy/oci/create_infra.py`）
1. OCI CLI を短いパスの venv に入れる（`%USERPROFILE%` 配下はパスが長すぎて失敗する）: `python -m venv C:\oci` → `C:\oci\Scripts\python -m pip install oci-cli`
2. `C:\oci\Scripts\oci session authenticate --region ap-tokyo-1` でブラウザからログインし、API キーを登録して `~/.oci/config` を API キー方式にする。
3. `C:\oci\Scripts\python deploy/oci/create_infra.py` を実行する。何度実行してもよい。
   - VCN `10.0.0.0/16`、公開サブネット、セキュリティリスト（22/tcp、500・4500/udp だけ）、予約済み公開 IP を作る。
   - VM は A1.Flex（2 OCPU・12GB）を試し、容量不足が続けば E2.1.Micro（1GB）に切り替える。結果は `deploy/secrets/oci_state.json`。

### 2.2 VM の初期設定（`deploy/vm_setup.sh`）
`scp deploy/vm_setup.sh <VM>:/tmp/ && ssh <VM> sudo bash /tmp/vm_setup.sh` で、Docker、strongSwan、Tailscale、スワップ（メモリ 2GB 未満のとき）、iptables（IKE・ESP の許可）を入れる。そのあと `sudo tailscale up` でログインする。
- **Tailscale の DNS は受け取らない**（スクリプトが `--accept-dns=false` にする）。自宅の DNS（Pi-hole など）が落ちると、VM の名前解決が全部止まるため。
- **経路も受け取らない**（`--accept-routes` を付けない）。自宅 LAN へは IPsec で行く。
- Tailscale の管理画面で、VM の **Disable key expiry** を設定しておく（鍵が切れると外から見られなくなる）。

### 2.3 アプリの配備
1. リポジトリは private なので、VM に GitHub の認証情報を置かず、手元から送る: `git archive HEAD` の tar を scp して展開する。
2. `.env`（`.env.example` を参照）: `GEMINI_API_KEY`、`GEMINI_MODEL`、`GEMINI_REVIEW_API_KEY`（自動運転のレビュー用。請求先のある別のプロジェクトのキー）、`SWITCHBOT_TOKEN`、`SWITCHBOT_SECRET`。権限は 600。compose は `REVIEW_ENABLED=true` で起動するので、レビュー用のキーが空だと自動運転では操作しない（起動時に警告が出る）。
3. `data/layout.json`: 機器ごとに `ip_address`（エアコン・空清）か `device_id`（SwitchBot）と、部屋を表す `zone` を書く。各エアコンは同じ `zone` のセンサーで判断する。
4. `sudo docker compose up -d --build`。Web UI と自動運転（`AUTO_TUNE_INTERVAL_MINUTES`、既定 30 分。就寝時間帯は `SLEEP_AUTO_TUNE_INTERVAL_MINUTES`、既定 60 分）が 1 プロセスで起動する。

### 2.4 IPsec（自宅の RTX ⇔ VM）
- VM 側: `deploy/strongswan/home.conf.tmpl` の `@@...@@` を埋めて `/etc/swanctl/conf.d/home.conf` に置き、`swanctl --load-all`。PSK は `deploy/secrets/`（git の管理外）に置く。
- RTX 側: トンネルを1つ足し、VM の公開 IP を相手に IKEv2・NAT トラバーサル・DPD で接続し、`10.0.0.0/24` への経路をトンネルに向ける。
- **設定の投入は、管理者パスワードを AI に渡さずに済む手段で行う**（RTX830 は SSH での昇格に管理者パスワードが要る）。投入前に現在の設定を保存し、差分を確認してから入れる。
- 確認: VM で `swanctl --list-sas`（ESTABLISHED と INSTALLED）、`ping 192.168.0.1`。

---

## 3. 運用

| やること | コマンド・場所 |
|---|---|
| 画面を見る | Tailscale につないだ端末で `http://<VM の 100.x>:8000` |
| ログ | `sudo docker compose logs -f` |
| 再起動・停止 | `sudo docker compose restart` ／ `sudo docker compose down` |
| 自動制御の判断の記録 | ホストの `data/decisions.jsonl`（1 判断 1 行。5MB を超えると `.1` に退避） |
| 1 回だけ診断 | `sudo docker compose exec sharp-aircon-controller python -m src.cli eval` |
| 機器の探索（自宅 LAN の PC で） | `EchonetClient().discover_devices()`（マルチキャストは IPsec を通らない） |

### 3.1 動作の決まり
- **エアコンごとに判断・制御する。** 変更の間隔（既定 15 分）、温度の段階変更（±1℃）、安全範囲（冷房 24〜28.5℃、暖房 19〜24℃）は台ごとに守る。空気清浄機の変更間隔はエアコンと別。
- **手動操作は利用者の上書き。** 画面・MCP からの操作は自動運転の段階変更と間隔を通らず、18〜30℃の整数だけを受け付ける。エアコンが複数あるときは `device_id` で対象を指定する。
- **最新の状態が取れない機器には書き込まない**（取得に失敗してキャッシュから補った値は表示・判断の参考にだけ使う）。
- **寒い季節は冷房・除湿にしない。** 本日の最高気温が 20℃ 未満（取れなければ外気温 16℃ 未満、どちらもなければ 12〜2 月）の日は、自動制御（Gemini・内蔵ルールとも）の冷房・除湿への切り替えを拒否する。冷房・除湿のまま居住域が 23℃ 未満、または「寒い」と言われたら、暖房 21℃（「寒い」なら 22℃）へ切り替える。逆に、天井以外のセンサーで最も低い温度が 23℃ 以上なら「寒い」と言われない限り、また「暑い」と言われたら、暖房は入れない（停止中の機器の起動も、ほかのモードからの切り替えもしない）。停止中で起動しない機器には設定を送らない。しきい値は `COLD_SEASON_*`・`WINTER_HEAT_*` で変えられる。手動操作は対象外。
- **自動運転中（設定温度が未定義）のエアコンの温度は変えない。** 冷房・暖房へ明示的に切り替えるときだけ、安全範囲内の温度を設定する。風向に未対応の機種には風向を送らない。
- 画面の状態は 60 秒ごとに更新する（SwitchBot API の 1 日 10,000 回の上限を守るため）。

### 3.2 外部 API の枠と料金
- Gemini: `gemini-3.5-flash-lite` は 1 日 500 回（エアコン 2 台×30 分で約 96 回。就寝時間帯は 60 分間隔なのでさらに少ない）。上限に達すると、その日は内蔵のルールで判断する。請求先のないプロジェクトのキーなので課金はされない。
- Gemini（レビュー）: 自動運転で一次判断が「変えたほうがいい／迷う」ときだけ、請求先のある別のプロジェクトのキーで `gemini-4-hydrogen` を呼ぶ（有料。Google AI Ultra に付く Cloud クレジットから引かれる）。1 日の上限は `REVIEW_MAX_PER_DAY`（既定 48 回、2 台の合計、失敗も数える）で、上限・失敗のときは操作しない。
- 料金はクレジット（月 ¥6,329。Alexa スキルと同じ請求先アカウントで分け合う）の内側に収める。三重に止める: アプリが1回ごとのトークン数から料金を計算し、月 `REVIEW_MONTHLY_LIMIT_JPY`（既定 1,200 円）に達したらその月はレビューしない。呼ぶ前に、入力の大きさと出力（思考を含む）の上限 `REVIEW_MAX_OUTPUT_TOKENS`（既定 8,192）から求めた最悪の額を仮に引き、応答のトークン数で実費に置き換える。状態ファイルが無い・読めないときは呼ばない。料金の換算は `REVIEW_JPY_PER_USD`（既定 170 円）で高めに見積もる。AI Studio のプロジェクトの月の上限（aircon-review 1,500 円、alexaskill 3,500 円）で API 自体が止まる。請求先アカウントの予算アラート（全体 6,300 円、aircon-review 1,500 円。クレジット適用前の額）でメールが届く。
- SwitchBot: 1 日 10,000 回。自動運転（ハブ 2 台×30 分で約 96 回）と画面（60 秒ごと）で合わせて 3,000 回未満。

### 3.3 機器について分かっていること（2026-10-31 実測）
- SHARP の機器は、要求の送信元ポートではなく **UDP 3610 番に応答を返す**。クライアントは 3610 番を使って送受信する（同じホストで 3610 を使う別のプログラムと併用しない）。
- エアコン（AC-R56ATC、AC-R22AW）は風向（A4）に未対応。自動運転中は設定温度（B3）が未定義（0xFD）。
- 空気清浄機は温度・湿度・汚れ（BA/BB/C1）に未対応。温湿度は SwitchBot Hub 2 で測る。
