# sharp-aircon-controller

家のエアコン2台と空気清浄機を、部屋ごとの温湿度と天気を見ながら AI が自動運転するソフトウェアです。自宅の PC を切っていても、無料のクラウド VM で一日中動きます。

- **AI の二段判断**: Gemini が運転の変更を提案し、別のモデルがその提案をレビューしてから機器に送ります。レビューには1日の回数と月の料金の上限があります。
- **安全の歯止め**: 短い間隔での変更、極端な設定温度、読めない機器への書き込みは、AI の判断より先に止めます。乳幼児のいる部屋を冷やしすぎない下限もあります。
- **部屋ごとの判断**: SwitchBot の温湿度計、空気清浄機、エアコンの吸い込み温度を部屋ごとにまとめ、天井付近と人のいる高さの温度差も見ます。
- **Web 画面**: 間取りの上に機器を置き、推定した温度分布と、AI が何をなぜ変えたかを表示します。
- **Alexa と MCP**: 「寝室が寒い」のような声での調整や状態の確認ができます。Claude などの AI エージェントからも MCP で操作できます。

## 構成

```
[ クラウドの VM（Docker） ] ── SwitchBot のクラウド API（温湿度）
   Web 画面・自動運転・要約
        │ Tailscale（必要なポートだけを許可）
        ▼
[ 自宅の Home Assistant ] ── ECHONET Lite ──▶ SHARP のエアコン・空気清浄機
```

VM は家の LAN に入らず、Tailscale 越しに Home Assistant の API だけを使います。Web 画面は Cloudflare Access のログインの後ろにあり、外から直接届くのは Alexa の受け口だけです。受け口は Amazon の署名・証明書・時刻・スキル ID を確かめ、合わない要求は機器に触れる前に断ります。

## 試してみる（モック）

機器も API キーもなしで、Web 画面と判断の流れを試せます。Python 3.10 以上が必要です。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m src.web.app --mock      # http://127.0.0.1:8000
.\.venv\Scripts\python -m src.cli --mock status   # 測定値と運転状態
.\.venv\Scripts\python -m src.cli --mock eval     # AI の判断だけ（機器に書かない）
```

MCP サーバーは `python -m src.mcp.server --mock` で起動します（stdio）。

## 自分の家で使う

1. `.env.example` を `.env` に写し、Home Assistant・SwitchBot・Gemini・Alexa の値を入れます。
2. `data/layout.example.json` を元に、`data/layout.json` に部屋と機器を書きます。
3. クラウドで動かす手順は [docs/cloud_deployment_guide.md](docs/cloud_deployment_guide.md) にあります。VM の作成、Tailscale、配備（組み立て → 書き込みなしの確認 → 入れ替え → 戻し）の順に書いてあります。
4. Alexa スキルは `deploy/alexa/` にあります。`skill.json` の受け口の URL を自分のドメインに変えてから登録します。

このリポジトリに書かれたアドレス・機器 ID・ドメインはすべて見本の値です。

## テスト

```powershell
.\.venv\Scripts\python -m pytest -q
```

## 文書

- [docs/architecture.md](docs/architecture.md) — 全体の構成
- [docs/ai_decision_spec.md](docs/ai_decision_spec.md) — AI の判断の決まり
- [docs/ha_route_design.md](docs/ha_route_design.md) — Home Assistant 経由の設計
- [docs/map_ui_spec.md](docs/map_ui_spec.md) — Web 画面
- [docs/mcp_spec.md](docs/mcp_spec.md) — MCP のツール

## ライセンス

[MIT](LICENSE)
