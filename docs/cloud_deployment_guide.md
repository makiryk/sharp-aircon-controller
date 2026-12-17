# クラウド常時稼働ガイド（OCI Always Free ＋ Tailscale ＋ Home Assistant）

プロジェクト: `sharp-aircon-controller`  
版数: 3.0.0（2026-12-15）

---

## 1. 全体構成

自宅の PC を切っても、OCI の無料 VM が室温・湿度を監視し、エアコンを自動運転し続ける。VM は自宅の LAN に入らない。**Tailscale** で自宅の Home Assistant（HA）の REST API だけに届き、HA がエアコンと空気清浄機を ECHONET Lite で操作する。Web UI も Tailscale 経由でだけ見る（インターネットには公開しない）。設計は [ha_route_design.md](ha_route_design.md)。

```
[ OCI VM（Ubuntu 24.04）tag:aircon-vm ] ── SwitchBot のクラウド API（Hub 2 ×2 の温湿度）
  ・Docker: Web UI（8000）、自動運転、HA 向けの要約（8001）を 1 プロセスで常駐（restart: always）
        │ Tailscale（VM → HA は 80 番だけ、HA → VM は 8001 番だけを許す）
        ▼
[ 自宅 LAN: Home Assistant（Raspberry Pi）tag:home-assistant ]
        │ ECHONET Lite
        ▼
  SHARP エアコン 2 台、空気清浄機 1 台
```

---

## 2. 構築手順

### 2.1 OCI のネットワークと VM（`deploy/oci/create_infra.py`）
1. OCI CLI を短いパスの venv に入れる（`%USERPROFILE%` 配下はパスが長すぎて失敗する）: `python -m venv C:\oci` → `C:\oci\Scripts\python -m pip install oci-cli`
2. `C:\oci\Scripts\oci session authenticate --region ap-tokyo-1` でブラウザからログインし、API キーを登録して `~/.oci/config` を API キー方式にする。
3. `C:\oci\Scripts\python deploy/oci/create_infra.py` を実行する。何度実行してもよい。
   - VCN `10.0.0.0/16`、公開サブネット、セキュリティリスト（22/tcp だけ）、予約済み公開 IP を作る。
   - VM は A1.Flex（2 OCPU・12GB）を試し、容量不足が続けば E2.1.Micro（1GB）に切り替える。結果は `deploy/secrets/oci_state.json`。

### 2.2 VM の初期設定と、HA 側の準備
`scp deploy/vm_setup.sh <VM>:/tmp/ && ssh <VM> sudo bash /tmp/vm_setup.sh` で、Docker、Tailscale、スワップ（メモリ 2GB 未満のとき）を入れる。そのあと `sudo tailscale up` でログインする。
- **Tailscale の DNS は受け取らない**（スクリプトが `--accept-dns=false` にする）。自宅の DNS（Pi-hole など）が落ちると、VM の名前解決が全部止まるため。
- **経路も受け取らない**（`--accept-routes` を付けない）。

HA 側は、ha-pi-mcp の構築手順書 14.10 の 1〜4 を行う（VM 用のユーザーと長期アクセストークン、tailnet のポリシーとタグ、鍵の期限の無効化）。

### 2.3 アプリの配備（`deploy/vm_deploy.sh`）
初回は、VM の `~/sharp-aircon-controller` に次の2つだけを置いておく（2回目からは今の版のものが引き継がれる）。
- `.env`（`.env.example` を参照。権限は 600）: `GEMINI_API_KEY`、`GEMINI_MODEL`、`GEMINI_REVIEW_API_KEY`（自動運転のレビュー用。請求先のある別のプロジェクトのキー）、`SWITCHBOT_TOKEN`、`SWITCHBOT_SECRET`、`ALEXA_SKILL_ID`（Alexa スキルの ID。受け口 `/api/alexa/skill` だけは Cloudflare Access のログインを通らずに外から届くので、署名・時刻・この ID でアプリが送り主を確かめる。空だと Alexa からの要求もすべて 400 で拒む）。compose は `REVIEW_ENABLED=true` で起動するので、レビュー用のキーが空だと自動運転では操作しない（起動時に警告が出る）。HA の分（`DEVICE_BACKEND`・`HA_URL`・`HA_TOKEN`・`WEB_SUMMARY_*`）はスクリプトが書く。
- `data/layout.json`: 機器ごとに `ip_address`（エアコン・空清。HA 経由では機器を見分ける名前として使う）か `device_id`（SwitchBot）と、部屋を表す `zone` を書く。各エアコンは同じ `zone` のセンサーで判断する。HA のエンティティ（`ha_entities`）は、スクリプトが `deploy/ha_entities.json` から入れる。

手順（PC の PowerShell で、リポジトリのフォルダから。VM に GitHub の認証情報は置かず、手元から送る）:
1. 配備する変更をすべてコミットし（`git status` が空）、`git archive --format=tar -o "$env:TEMP\aircon.tar" HEAD`
2. `scp "$env:TEMP\aircon.tar" deploy/vm_deploy.sh oci-aircon:/tmp/`
3. `ssh -t oci-aircon bash /tmp/vm_deploy.sh stage /tmp/aircon.tar` — 今の `.env` と `data` を写した新しい版を `<アプリ>.next` に作る。動いている版には触れない。`HA_TOKEN` が無ければ聞かれるので貼る（表示されない）。
4. `ssh oci-aircon bash /tmp/vm_deploy.sh check` — 新しい版で3台を読む。**書き込まない。** 時刻の同期、Tailscale のアドレス、HA に届くことも確かめる。1台でも読めなければ失敗で終わる。
5. `ssh oci-aircon bash /tmp/vm_deploy.sh eval` — 判断だけを行う。**書き込まない。** 内容がおかしくないかを見る。
6. `ssh oci-aircon bash /tmp/vm_deploy.sh switch` — もう一度 check をしてから入れ替える。**起動の直後から自動制御がエアコンを操作する。** 起動しなければ前の版に戻る。起動した後、周期が回って3台とも読めたことまで確かめる（最大で数分）。SSH が切れても最後まで進み、記録は `<アプリ>.deploy.log` に残る。
7. 戻すとき、または switch が途中で止まったときは `ssh oci-aircon bash /tmp/vm_deploy.sh rollback`。前の版は `<アプリ>.prev`、戻す前の版は `<アプリ>.failed` に残る（どちらにも `.env` が入っているので、要らなくなったら消す）。

HA と VM の Tailscale のアドレス（`HA_URL`・`SUMMARY_HOST`）は、リポジトリに入れず VM の `~/.aircon-deploy.env` に書く（`HA_URL="${HA_URL:-http://<HA の 100.x>}"` の形。スクリプトの既定値は見本）。一時的に変えるときは環境変数で渡す。HA のエンティティの名前を変えるときは、`deploy/ha_entities.json` も直して配備し直す。

### 2.4 配備の後
- ha-pi-mcp の構築手順書 14.10 の 5 で、HA が VM の要約（`http://<VM の 100.x>:8001/api/summary`）を読むようにする。
- 自動制御を止めたいときは、Web UI のスイッチをオフにする。コンテナを起動し直すとオンに戻る。
- IPsec でつないでいた VM では、HA 経由で動くことを確かめた後に、使わなくなったものを消す。SSH の画面を1つ開いたまま行い、済んだら別の画面から SSH でつながることを確かめてから閉じる。
  1. VM: `ssh oci-aircon bash /tmp/vm_deploy.sh cleanup-ipsec`（strongSwan と、UDP 500・4500 と ESP の許可）
  2. OCI: `deploy/oci/create_infra.py` を実行する（セキュリティリストが 22/tcp だけになる。既存の VM と公開 IP はそのまま使われる）。IPSec 接続・CPE・DRG を作っていれば、コンソールで消す

---

## 3. 運用

| やること | コマンド・場所 |
|---|---|
| 画面を見る | Tailscale につないだ端末で `http://<VM の 100.x>:8000` |
| ログ | `sudo docker compose logs -f` |
| 再起動・停止 | `sudo docker compose restart` ／ `sudo docker compose down` |
| 自動制御の判断の記録 | ホストの `data/decisions.jsonl`（1 判断 1 行。5MB を超えると `.1` に退避） |
| 1 回だけ診断 | `sudo docker compose exec sharp-aircon-controller python -m src.cli eval` |
| 自動制御を止める | Web UI のスイッチ。コンテナごと止めるなら `sudo docker compose down` |
| HA か Tailscale が止まって VM から操作できないとき | HA の画面（LAN か Tailscale の端末から）か、エアコンのリモコンで止める |
| トークンが漏れたとき・VM が乗っ取られたとき | ha-pi-mcp の復旧手順書 4.3 |
| 機器の探索（自宅 LAN の PC で） | `EchonetClient().discover_devices()` |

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
- 料金はクレジット（月 ¥6,329。Alexa スキルと同じ請求先アカウントで分け合う）の内側に収める。三重に止める: アプリが1回ごとのトークン数から料金を計算し、月 `REVIEW_MONTHLY_LIMIT_JPY`（既定 1,200 円）に達したらその月はレビューしない。呼ぶ前に、入力の大きさと出力（思考を含む）の上限 `REVIEW_MAX_OUTPUT_TOKENS`（既定 8,192）から求めた最悪の額を仮に引き、応答のトークン数で実費に置き換える。状態ファイル（`data/review_state.json`）が読めないときは、上限まで使ったものとして呼ばない。無いときは 0 から数えるので、消さない（配備のスクリプトが引き継ぐ）。料金の換算は `REVIEW_JPY_PER_USD`（既定 170 円）で高めに見積もる。AI Studio のプロジェクトの月の上限（aircon-review 1,500 円、alexaskill 3,500 円）で API 自体が止まる。請求先アカウントの予算アラート（全体 6,300 円、aircon-review 1,500 円。クレジット適用前の額）でメールが届く。
- SwitchBot: 1 日 10,000 回。自動運転（ハブ 2 台×30 分で約 96 回）と画面（60 秒ごと）で合わせて 3,000 回未満。

### 3.3 機器について分かっていること（2026-10-31 実測。1つ目は ECHONET Lite で直接つなぐとき〔`DEVICE_BACKEND=echonet`〕だけの話）
- SHARP の機器は、要求の送信元ポートではなく **UDP 3610 番に応答を返す**。クライアントは 3610 番を使って送受信する（同じホストで 3610 を使う別のプログラムと併用しない）。
- エアコン（AC-R56ATC、AC-R22AW）は風向（A4）に未対応。自動運転中は設定温度（B3）が未定義（0xFD）。
- 空気清浄機は温度・湿度・汚れ（BA/BB/C1）に未対応。温湿度は SwitchBot Hub 2 で測る。
