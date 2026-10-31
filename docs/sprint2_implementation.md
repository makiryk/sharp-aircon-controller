# スプリント2 実装メモ

## 実行方法

リポジトリ直下で実行します。実機利用時は `data/layout.json` と `.env` の機器IP・SwitchBot認証情報を設定してください。

```powershell
.\.venv\Scripts\python -m src.cli --mock status
.\.venv\Scripts\python -m src.cli --mock eval
.\.venv\Scripts\python -m src.cli tune
.\.venv\Scripts\python -m src.cli tune --force
.\.venv\Scripts\python -m src.cli daemon --interval 10
.\.venv\Scripts\python -m pytest -q
```

`eval` は機器へ送信せず、変更時刻も更新しません。`status` は各センサー、エアコン状態、`vertical_temp_diff`（SI）、`human_zone_di`（DI）をJSON表示します。`--mock` はAI・機器をともに模擬し、レイアウト未設定時のみサンプルを使用します。

## 判断と安全制御

- Gemini REST APIのJSONスキーマ出力をパースし、コマンド値も検証します。タイムアウト・不正JSON・通信失敗時は依頼内容を優先し、仕様書の単純な現状維持に代えて決定論的な工学ルールへ移行します。
- 過冷却、適温での高湿度、成層化、快適域を判定します。過冷却ルールと快適域が重なるDI 65〜68は、依頼にあるDI<68の冷え回避を優先します。暖房では冷房用の24℃基準を適用せず、19℃未満で設定を上げます。
- 最短変更間隔900秒、冷房24〜28.5℃、暖房19〜24℃、原則±1℃を適用します。現在設定が安全範囲外ならハードリミットを優先します。`force` はインターバル・居住域変化の待機を解除しますが、温度制限と入力検証は解除しません。
- SafetyGuard単体は設定温度差0.3℃以内の変更を除去します。コントローラーは前回制御時の居住域温度差0.3℃以内かつDI差0.5以内の場合、温度だけの変更を抑止します。除湿モード・気流の変更は残します。
- ECHONETの整数温度制約に合わせ、提案温度は現在値側へ丸め、上向きは水平へ変換します。冷房上限28.5℃に対する実機送信上限は28℃です。空気清浄機の風量変更はEPC A0経由です。
- 変更時刻は送信成功後だけ更新します。エアコン送信後に清浄機送信が失敗した場合も、成功済み変更のインターバルは維持します。ループは失敗を記録し、次の周期で再試行します。

## 検証範囲と制約

実機・実Gemini接続は未検証です。GeminiはHTTPモック、ECHONETは既存のプロトコルテストとモックで確認します。対応方式はECHONETです。停止中のエアコンをルール推論で自動起動しません。

変更時刻はコントローラーのメモリ内で管理するため、プロセス再起動や別のCLI `tune` 呼び出しには引き継がれません。継続的なチャタリング防止には同一の `daemon` プロセスを使用してください。

Geminiの出力形式は[公式Structured Outputs資料](https://ai.google.dev/gemini-api/docs/structured-output)を参照しています。
