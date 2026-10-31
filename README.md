# sharp-aircon-controller

SHARPエアコンの自動運転を、SwitchBot温湿度計やSHARP空気清浄機など複数のIoTセンサーデータおよびGemini等のAIを活用して真に快適な運転設定へと自動最適化するソフトウェア・MCPサーバーです。

## 主な機能
- **ルンバ風 簡易フロアマップUI**: ロボット掃除機のようにWebブラウザ上で間取り・家具・機器配置（高さや人の滞在位置）を視覚的・直感的にマッピング可能。
- **温湿度ヒートマップ＆気流可視化**: 各センサーの測定値から室内のリアルタイム温度分布（グラデーション）を描画し、AIの制御理由や気流の向きを表示。
- **ローカルECHONET Lite制御**: クラウド障害に左右されない同一LAN内での低遅延・高信頼なエアコン操作（ON/OFF、冷房/暖房/除湿、設定温度、風量・風向）および空気清浄機センサー取得。
- **マルチIoTセンサー連携**: 居住空間のSwitchBot温湿度計、空気清浄機の温湿度・空気質、エアコン吸込温度を空間配置とともに統合。
- **Gemini AI最適化エンジン**: 不快指数・湿度・上下/水平温度ムラ・生活リズムを踏まえ、冷えすぎ・暖房不足を防止する最適な運転パラメータを判定。
- **MCP (Model Context Protocol) サーバー**: Claude DesktopやAntigravity等のAIエージェントから対話的にエアコンの診断・制御が可能。
- **安全フェイルセーフ**: チャタリング防止（最短運転変更インターバル制限）、異常値ガード、通信途絶時の状態維持。

## コマンドライン（CLI）操作

定期監視デーモンやワンショット診断をCLIから実行できます。

```powershell
# 現在の各センサー温湿度、成層化度、不快指数を表示
.\.venv\Scripts\python -m src.cli --mock status

# AIによる最適化診断のみを実行（適用なし）
.\.venv\Scripts\python -m src.cli --mock eval

# AIによる最適化診断を実行し、エアコンへ即時適用（--force でインターバル制限無視）
.\.venv\Scripts\python -m src.cli --mock tune --force

# 10分おきに自動監視・最適制御を行うデーモンを起動
.\.venv\Scripts\python -m src.cli --mock daemon --interval 10
```

## Web UIとMCPの起動

依存パッケージを仮想環境へインストールし、デモを起動します（Node等は不要）。

```powershell
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m src.web.app --mock
```

## クラウド常時稼働（OCI ＋ Tailscale ＋ Docker）

自宅PCを起動せずに24時間365日常時自動稼働させる手順は、[クラウド常時稼働ガイド（docs/cloud_deployment_guide.md）](docs/cloud_deployment_guide.md) を参照してください。

```bash
# Docker Compose によるワンタッチ常時起動
docker compose up -d
```

ブラウザで `http://127.0.0.1:8000` を開きます。家具・機器をドラッグし、詳細欄でサイズ・設置高さ・吹き出し角度を変更して「レイアウト保存」を押すと `data/layout.json` に保存されます。温度分布はIDW法（距離の二乗による逆数重み、透明度0.4）の推定値で、3秒ごとにセンサー値を更新します。「Tune」はAI診断と必要な機器操作を実行します。モックモードの測定値は固定値です。

実機では `.env` の機器IP・SwitchBot認証情報・Geminiキーを設定し、`--mock` を外します。保存済みレイアウトがなければ `data/layout.example.json` を読み込みます。UIのドラッグ中の変更は保存するまでサーバーへ反映されません。

MCPホストのコマンドを仮想環境のPython、引数を以下に設定します。

```powershell
.\.venv\Scripts\python -m src.mcp.server --mock
# ファイル指定も利用可能
.\.venv\Scripts\python src/mcp/server.py --mock
```

作業ディレクトリはこのリポジトリのルートです。stdioで5ツール（測定値・運転状態・設定変更・配置取得・AI診断）を公開します。実機利用時は `--mock` を外します。手動設定温度は既存のECHONET B3実装に合わせ18〜30℃の整数を受け付け、`upper` は `horizontal` に変換します。UIとMCPを別プロセスで起動した場合、コントローラーの状態や排他ロックは共有されません。配置変更は各プロセスを再起動して読み込み直してください。

```powershell
.\.venv\Scripts\python -m pytest -q
```
