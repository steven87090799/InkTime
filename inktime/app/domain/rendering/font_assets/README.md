# InkTime 內建繁體中文字型

字型清單與 SHA-256 對應此目錄實際資產；由「渲染」頁選取，預設為 `builtin:iansui`。自訂 TTF／OTF／TTC 上傳上限 64 MiB，保存於 `/data/fonts`，不覆寫 repository 內建字型。正式發布逐字檢查 cmap，缺字會停止而不靜默 fallback。

InkTime 只在電子紙短文案渲染時載入目前選取的字型，不會把兩套字型同時常駐記憶體。

| 檔案 | Web 介面風格 | 固定版本 | 上游 | 授權 |
|---|---|---|---|---|
| `Iansui-Regular.ttf` | 手寫風格 | Iansui v1.020 | [ButTaiwan/iansui](https://github.com/ButTaiwan/iansui/tree/v1.020) | SIL Open Font License 1.1；見 `Iansui-OFL.txt` |
| `LXGWWenKaiTC-Regular.ttf` | 文青風格 | LXGW WenKai TC v1.522 | [lxgw/LxgwWenKaiTC](https://github.com/lxgw/LxgwWenKaiTC/tree/v1.522) | SIL Open Font License 1.1；見 `LXGWWenKaiTC-OFL.txt` |

[Iansui v1.020 發行頁](https://github.com/ButTaiwan/iansui/releases/tag/v1.020) 的標籤是來源版本。審查記錄中此檔案的 name ID 5 為 1.012。兩項分開顯示，載入時使用固定檔案摘要，發行檔對應關係待統一核對。

固定檔案 SHA-256：

- Iansui：`7f1aa62e9dcbf40d0ce41a5d3f1e5ea602e66c295778ac6fefb6b84d8ed08bd5`
- LXGW WenKai TC：`b1a0795862c1415bf3f393ea50b2a4ea6275012cf5bad3f94feeb1222f555731`

兩套字型皆可依各自隨附的 SIL OFL 1.1 條款免費使用及隨 InkTime 散布。字型保留名稱及衍生作品規定以各授權檔為準。
