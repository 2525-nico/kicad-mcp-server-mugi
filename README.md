# kicad-mcp-server-mugi

KiCad プロジェクトを **読み取り専用** で参照できる MCP サーバーです。  
AI（Claude など）が現在のプロジェクト状態を把握し、KiCad の学習・設計レビューをサポートします。

GUI 操作は人間が行い、AI は「状況を理解して説明・アドバイスする」役割を担います。

---

## 特徴

- **読み取り専用** — KiCad ファイルを変更しません
- **トークン効率重視** — 座標・画像など不要なデータは返しません
- **ドリルダウン設計** — 概要 → 部品一覧 → 個別詳細の順で必要な情報を取得できます
- **パス省略機能** — `get_project_info` を一度呼ぶと、以降のツール呼び出しでパスを省略できます

---

## ツール一覧（10個）

| ツール | 概要 |
|---|---|
| `get_project_info` | プロジェクト概要（ファイル構成・部品数） |
| `get_board_summary` | 基板サイズ・層数・部品数・未配線数 |
| `get_schematic_summary` | 部品数・ネットラベル一覧 |
| `list_components` | 全部品の参照番号と値 |
| `get_component_info` | 指定部品の詳細（フットプリント・ピン接続先） |
| `get_component_connections` | 指定部品の各ピンがどの部品に繋がるか |
| `list_net_names` | ネット名一覧（`unconnected-` 除外オプションあり） |
| `get_net_connections` | 指定ネットに接続している全ピン |
| `get_drc_results` | PCB 設計ルールチェック結果 |
| `get_erc_results` | 回路図電気ルールチェック結果 |

---

## 必要なもの

- [KiCad](https://www.kicad.org/) 8.0 以上（`kicad-cli` と KiCad 付属 Python が必要）
- Node.js 18 以上
- KiCad 付属 Python への `kicad-skip` インストール

```powershell
# Windows の例（バージョンに合わせてパスを変更）
"C:\Program Files\KiCad\10.0\bin\python.exe" -m pip install kicad-skip
```

---

## インストール

```powershell
git clone https://github.com/yourname/kicad-mcp-server-mugi
cd kicad-mcp-server-mugi
npm install
npm run build
```

---

## Claude Desktop への設定

`%APPDATA%\Claude\claude_desktop_config.json` の `mcpServers` に追加します。

```json
"kicad-mugi": {
  "command": "node",
  "args": ["C:\\Users\\yourname\\kicad-mcp-server-mugi\\dist\\index.js"],
  "env": {
    "KICAD_PYTHON": "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe",
    "PYTHONPATH": "C:\\Program Files\\KiCad\\10.0\\lib\\python3\\dist-packages"
  }
}
```

KiCad のバージョンに合わせてパスを変更してください。

---

## 使い方

Claude に KiCad ファイルのパスを伝えるだけで使えます。

```
C:\Users\yourname\projects\myboard\myboard.kicad_pro を調べて
```

`get_project_info` が呼ばれてプロジェクト概要が返ってきたら成功です。  
以降のツール呼び出しではパスを省略できます。

### 典型的な使い方

```
このプロジェクトの基板サイズと部品数を教えて
→ get_project_info → get_board_summary

U1 の各ピンがどこに繋がっているか一覧で見たい
→ get_component_connections(ref="U1")

DRC エラーの内容を説明して、どう直すか教えて
→ get_drc_results
```

---

## ライセンス

MIT
