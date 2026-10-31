# クラウド常時稼働ガイド（OCI Always Free ＋ Tailscale 構築手順書）

プロジェクト: `sharp-aircon-controller`  
版数: 1.0.0  
作成日: 2026-10-31  

---

## 1. 全体概要

自宅のPCの電源を落としても、クラウド上の無料VM（Oracle Cloud Always Free）が24時間365日体制で室温・湿度を監視し、AI自動最適化ループを実行し続けます。

自宅に導入済みの **Tailscale** を活用することで、クラウドサーバーと自宅LANを安全な仮想プライベートトンネル（暗号化L3メッシュ）で直結し、**クラウドから自宅エアコン・空気清浄機のローカルIP（`192.168.x.x`）へ直接 ECHONET Lite（UDP 3610）通信を送受信**します。

```
[ OCI Always Free VM (Ubuntu / 完全無料) ]
  ・Tailscale (自宅Tailnetに参加)
  ・Docker Compose (Web UI + 自動監視デーモンが常時自動稼働)
      │
      │ 【Tailscale 暗号化メッシュトンネル】
      ▼
[ 自宅 LAN (192.168.1.0/24) ]
  ・Tailscale サブネットルーター（自宅PC / ラズパイ / 常時稼働機）
  ・SHARP エアコン (192.168.1.50)  <── [ローカル ECHONET Lite UDP 制御]
  ・SHARP 空気清浄機 (192.168.1.51) <── [温湿度・風量制御]
  ・SwitchBot 温湿度計 & Hub
```

---

## 2. 構築手順（5ステップ）

### Step 1: OCI Always Free インスタンスの作成

1. **Oracle Cloud にサインイン**:
   - [Oracle Cloud コンソール](https://cloud.oracle.com/) にログインします。
2. **コンピュート・インスタンスの作成**:
   - ナビゲーションメニュー > [コンピュート] > [インスタンス] > **[インスタンスの作成]** をクリック。
   - **イメージ**: `Canonical Ubuntu 24.04` または `22.04 Minimal`
   - **シェイプ**:
     - 推奨: `Ampere (ARM)` - 1〜2 OCPU / 6〜12GB RAM（Always Free対象、広大なメモリで快適）
     - または: `VM.Standard.E2.1.Micro (AMD)` - 1 OCPU / 1GB RAM（Always Free対象）
   - **SSHキー**: ご自身の公開鍵を保存・登録します。
   - [作成] をクリックして、数分でインスタンスが起動します。

---

### Step 2: Tailscale による自宅LANとの接続

#### 2.1 自宅側のTailscaleマシンで「サブネットルーター」を有効化
自宅LAN内のマシン（常時起動しているPC、ラズパイ、NAS、またはHome Assistantなど）で、自宅のローカルサブネット（例: `192.168.1.0/24`）をTailscaleに広報（Advertise）します。

```bash
# 自宅のTailscaleマシンで実行（IP範囲はご自宅のルーターに合わせて調整）
sudo tailscale up --advertise-routes=192.168.1.0/24
```
- Tailscale の管理画面（[admin.tailscale.com](https://login.tailscale.com/admin/machines)）で対象マシンの `...` メニューから **[Edit route settings]** を開き、広報したサブネットにチェックを入れて承認（Approve）します。

#### 2.2 OCI クラウドサーバーに Tailscale をインストール
OCI の Ubuntu インスタンスに SSH 接続し、Tailscale を導入します。

```bash
# Tailscale のワンライナーインストール
curl -fsSL https://tailscale.com/install.sh | sh

# Tailscale にログインして自宅Tailnetに参加
sudo tailscale up --accept-routes
```
- ターミナルに表示される認証URLをブラウザで開き、ご自身のTailscaleアカウントで認証します。
- `--accept-routes` オプションにより、自宅マシンの広報したサブネット（`192.168.1.0/24`）へのルーティングが自動適用されます。

#### 2.3 疎通確認（重要）
OCI の VM から、自宅のエアコンのローカルIPへ疎通できるかテストします。

```bash
# 自宅のエアコンのIPへ ping（応答があれば接続成功！）
ping -c 3 192.168.1.50
```

---

### Step 3: OCI サーバーへの Docker 導入

```bash
# Docker の公式インストールスクリプト
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER

# 再ログインしてグループ反映
exit
# （再度 SSH 接続）
```

---

### Step 4: sharp-aircon-controller の配備と常時起動

#### 4.1 コードの配置
OCI サーバー上に本リポジトリを展開します。

```bash
git clone https://github.com/makiryk/sharp-aircon-controller.git
cd sharp-aircon-controller
```
*(プライベートリポジトリの場合は、ローカルPCから `scp` または `rsync` で転送しても構いません)*

#### 4.2 設定ファイル（`.env`）の作成
```bash
cp .env.example .env
nano .env
```
以下を設定します：
```ini
# Gemini API Key
GEMINI_API_KEY=AIzaSy...

# SwitchBot 認証情報
SWITCHBOT_TOKEN=xxxxxxxxxxxx
SWITCHBOT_SECRET=xxxxxxxxxxxx

# 自宅のエアコン・空気清浄機のローカルIP
SHARP_AIRCON_IP=192.168.1.50
SHARP_AIR_PURIFIER_IP=192.168.1.51

# 運用設定
WEB_HOST=0.0.0.0
WEB_PORT=8000
AUTO_TUNE_INTERVAL_MINUTES=10
MOCK_MODE=false
```

#### 4.3 コンテナのビルド ＆ バックグラウンド起動
```bash
# コンテナをビルドして常時起動デーモンとして開始
docker compose up -d --build
```

- これで完了です！
- `restart: always` が設定されているため、OCI VM が再起動しても自動でコンテナが立ち上がり、10分おきの自動運転ループとWeb UIが永続稼働します。

---

### Step 5: 外出先からフロアマップ Web UI を見る方法

Tailscale のおかげで、**外部に危険なポート開放（8000番）をする必要は一切ありません**。

1. **スマートフォンやノートPCに Tailscale アプリをインストール**して、自宅と同じアカウントでログインします。
2. OCI サーバーの **Tailscale IP**（例: `100.x.y.z`）を確認します：
   ```bash
   tailscale ip -4
   ```
3. 外出先のスマホやPCのブラウザから、**`http://100.x.y.z:8000`** を開くだけで、暗号化通信で安全にルンバ風フロアマップ画面にアクセスできます！

---

## 3. 運用・管理コマンド

```bash
# 稼働ステータスとログをリアルタイム確認
docker compose logs -f

# コンテナの再起動
docker compose restart

# 一時停止
docker compose down

# コンテナ内でワンショットAI診断を実行してみる
docker compose exec sharp-aircon-controller python -m src.cli eval
```
