# OpenTrading MCP-server

Shareable MCP-server for Vietnamese market research. Team internal first, public later.

- Transports: `stdio` (default, all 5 clients) + Streamable HTTP stateless `POST /mcp`. Legacy HTTP+SSE (`/sse`) đã gỡ 28/10/2026.
- Single full surface: **175 tools** (176 khi có websearch key). `--preset market|scan|quant|brief|intel` là alias deprecated — vẫn chạy nhưng đăng ký cùng một mặt bằng tool, client tự lọc.
- Backend: Postgres 16 + Redis 7 only. No MongoDB (`reports` PG JSONB replaces `vietstock_news`).
- Thời gian: ngày thị trường theo giờ VN (`Asia/Ho_Chi_Minh`, offset cố định +07:00 —
  candle/macro/snapshot/cycle dùng `vn_today()`); timestamp hệ thống (`fetched_at`, HTTP Date) là UTC.

## Quickstart (local, no deploy)

```bash
uv sync --frozen --extra dev                   # vnstock chỉ có trên index uv riêng (pyproject [tool.uv.sources])
uv run pytest tests/ -q
uv run opentrading-mcp serve                   # stdio for opencode/claude/cursor (full 175 tools)
uv run opentrading-mcp serve --http --port 8102     # LAN share
```

## Team LAN / Render

```bash
docker compose -f docker-compose.mcp.yml up -d
OPENTRADING_MCP_TRANSPORT=http OPENTRADING_MCP_URL=http://localhost:8102/mcp ...
```

See `configs/` for opencode / Claude / Cursor / Codex / Antigravity snippets,
`render.yaml` for public deploy, `.opencode/skills/render-deploy/SKILL.md` for deploy steps.

## Bảng chu kỳ (cycle_*, vn_asset_*, g_asset_*)

- Các tool đọc lấy số từ Postgres (`DATABASE_URL`). Bảng chưa có dữ liệu thì tool trả `availability: unavailable` và `*_check` báo `needs_refresh: true` (không bao giờ báo "mới" khi bảng trống).
- Seed/refresh toàn bộ **ngoài request**: `DATABASE_URL=... opentrading-mcp cycle-refresh` (giới hạn bằng `CYCLE_REFRESH_ONLY=cycle|vn|global`). Dữ liệu giá lấy qua vnstock thế hệ 6 (nguồn `ssi`, dự phòng `dnse`, khoá Open API riêng từng nguồn — xem [Khoá nguồn vnstock 6](#khoá-nguồn-vnstock-6)); khi nguồn báo giới hạn tần suất (`reason: upstream_rate_limited`) thì lùi lại 65s một lần rồi bỏ qua mã đó, và lỗi của job này không làm ngắt các tool tương tác (breaker riêng `vnstock-batch`). Không tự chạy; chạy thủ công hoặc qua job theo lịch do người vận hành quyết định.
- Tool ghi (`*_refresh`, `*_finalize`) chạy từng lệnh một, mỗi lần rebuild là một transaction. `MCP_CYCLE_WRITE=0` ẩn các tool ghi khỏi server.
- `opentrading-mcp verify` bỏ qua 4 tool ghi này (báo `skipped`) để không ghi lại bảng dùng chung trên server thật; chỉ đặt `OPENTRADING_VERIFY_WRITES=1` khi verify với database thử.
- `vn_asset_anchors`, `vn_asset_chains`, `g_asset_outlook` là dữ liệu nhập tay (không có lệnh refresh nào ghi).

## Khoá nguồn vnstock 6

Server dùng **vnstock thế hệ 6**, bản chính thức `6.0.0` (ghim trong `uv.lock`, chạy ở chế độ khách):
mỗi nguồn dữ liệu là một tài khoản Open API riêng, khoá đặt bằng biến môi trường, **không** commit.

> **Bản `6.0.0` dùng được tới 10/11/2027** (bản chính thức sống 365 ngày; bản RC chỉ ~30 ngày và nhà
> cung cấp có thể tắt sớm — 6.0.0rc5 bị tắt từ 11/11/2026). Hết hạn thì mọi tool lấy dữ liệu qua
> vnstock (nến, chỉ số, phái sinh, listing…) ngừng chạy. `source_status` → `upstreams.vnstock_release`
> đọc phán quyết trực tiếp từ `vnstock.status()` (dự phòng: bảng trong
> `src/opentrading_mcp/vnstock_release.py`) và cảnh báo từ 30 ngày trước hạn; workflow
> `vnstock-canary` kiểm mỗi 6 giờ. Nâng bằng `uv lock --upgrade-package vnstock` và chỉ ghim bản
> chính thức (test sẽ đỏ nếu `uv.lock` ghim bản RC).

| Nguồn | Cung cấp | Biến env |
|---|---|---|
| `ssi` | Danh sách mã toàn sàn, nến cổ phiếu/chỉ số/phái sinh (nguồn chính) | `SSI_API_KEY`, `SSI_API_SECRET` |
| `dnse` | Dự phòng cho nến, listing, phái sinh; nguồn duy nhất cho khớp lệnh (`equity_trades`) | `DNSE_API_KEY`, `DNSE_SECRET` (server tự chép sang `DNSE_API_SECRET` mà vnstock đọc) |
| `binance` | Crypto (không cần khoá) | — |

- **Không dùng `fhsc` và `fmp`** (quyết định của owner, 08/11/2026).
  - Tỷ giá, vàng và chỉ số thế giới chuyển sang **yfinance**: `vn_forex_ohlcv` (cặp tiền
    `<pair>=X`), `vn_global_index` (mã Yahoo, nhận cả tên thường gặp và mã MSN cũ),
    `vn_msn_fx_gold` (USDVND + vàng **hợp đồng tương lai** COMEX `GC=F` — Yahoo không có vàng
    spot). Tỷ giá ngân hàng `vn_retail_fx` lấy từ bảng công khai của **Vietcombank** (mua tiền
    mặt / mua chuyển khoản / bán), cache 1 giờ vì Vietcombank chỉ cho 1 request mỗi 5 phút.
  - Route vnstock chỉ có ở fhsc/tcbs đã chuyển nguồn: bảng giá (batch quote) lấy từ client DNSE
    riêng của dự án (dự phòng ssi khi DNSE không tới được, #118); BCTC và chỉ số tài chính lấy từ
    Vietstock financeinfo. Còn hồ sơ công ty chi tiết và giao dịch nội bộ trả `unavailable` với
    `reason: not_configured` (`vs_company_info` có tên/sàn/loại hình).
- `source_status` → `quota_info.chains` cho biết mỗi nhóm route còn nguồn nào trả lời được.
- `MCP_DISABLED_SOURCES` (vd. `dnse`): nguồn máy này không tới được thì bỏ qua thay vì chờ timeout.
  Không đặt thì Render tự tắt `dnse` (#118); chạy ở máy có IP Việt Nam thì mọi nguồn đều bật.
- Đăng ký khoá: developers.ssi.com.vn và DNSE; lưu qua env (Render env vars hoặc `.env` local,
  gitignore sẵn).
- Không còn hạn mức 60 request/phút phía Vnstock; giới hạn tần suất do từng nguồn quyết định.

## Kết nối tới MCP-server (dành cho team harness) — 3 bước là chạy

### Bước 0 — Admin cấp token (làm 1 lần duy nhất)

Team bearer là mật khẩu chung để gọi remote. Server không tự phát hành — admin tạo
rồi gán vào env (code đọc `MCP_BEARER_TEAM`, so bằng `hmac.compare_digest`):

```bash
# 1. Tạo secret (đã tạo sẵn 1 cái, xem cuối mục này)
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

# 2. Gán lên Render: Dashboard → service srv-dapvgk942hec73eb3khg
#    → Environment → thêm MCP_BEARER_TEAM=<secret> → Save (tự redeploy ~3 phút)
```

Token hiện tại do admin cấp (hỏi admin qua kênh nội bộ, **không commit vào git**).
Xoay token mỗi tháng: đổi env là xong, không đụng code.

### Bước 1 — Harness/opencode trỏ tới server (copy-paste)

Đúng 100% schema opencode remote (`type: "remote"`, xem
`packages/opencode/src/config/v2-compat.ts:45-53`). File mẫu: `configs/opencode-remote.jsonc`:

```json
{
  "mcp": {
    "servers": {
      "opentrading": {
        "type": "remote",
        "url": "https://opentrading-mcp-web.onrender.com/mcp",
        "headers": { "Authorization": "Bearer <TEAM_TOKEN>" },
        "oauth": false,
        "timeout": 30000
      }
    }
  }
}
```

4 điểm bắt buộc (sai 1 là không kết nối được):
- `"type": "remote"` — không phải `"streamable-http"`, sai key fail validation.
- `"oauth": false` — server là resource-server thuần, không có OAuth endpoints;
  bỏ trống thì opencode tự thử OAuth discovery và fail.
- `headers.Authorization` — thay `<TEAM_TOKEN>` bằng token Bước 0.
- `url` đúng `/mcp`. Server chỉ phục vụ Streamable HTTP (`/mcp`);
  mọi route ngoài `/healthz`, `/readyz`, `/.well-known/mcp.json` đều cần token.

Xong bước này thì restart opencode/harness → server `opentrading` hiện 175 tools là thành công.
Clients khác (Claude/Cursor/generic) dùng cùng URL + 3 headers dưới đây.

### Bước 2 — Verify kết nối (3 lệnh, kỳ vọng rõ ràng)

```bash
BASE=https://opentrading-mcp-web.onrender.com
HDR=(-H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -H "Authorization: Bearer $TEAM_TOKEN")

# 1. Liệt kê tools → kỳ vọng: 175 tools (đếm "name": 175 lần; 176 nếu có websearch key).
#    Lưu ý: response là SSE (dòng "data: {json}"), opencode parse tự động;
#    curl thì grep trên text thô như dưới. Nếu chỉ đếm được 66 → prod đang
#    chạy bản rất cũ (preset market trước 2026-10-05) → redeploy bản mới nhất.
curl -s -X POST "$BASE/mcp" "${HDR[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | grep -o '"name":' | wc -l

# 2. Gọi 1 tool → kỳ vọng: "availability":"available", VCB ~57,400
curl -s -X POST "$BASE/mcp" "${HDR[@]}" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"stock_overview","arguments":{"symbol":"VCB"}}}' | head -c 300

# 3. Đọc 1 prompt (workflow phân tích mã) → kỳ vọng: 7 bước analyze VCB
curl -s -X POST "$BASE/mcp" "${HDR[@]}" \
  -d '{"jsonrpc":"2.0","id":3,"method":"prompts/get","params":{"name":"ticker_analysis","arguments":{"symbol":"VCB"}}}' | head -c 300
```

Headers bắt buộc mỗi request: `Content-Type: application/json`,
`Accept: application/json, text/event-stream`, `Authorization: Bearer <TEAM_TOKEN>`.

### Thông tin server

| Thông tin | Giá trị |
|---|---|
| MCP endpoint | `https://opentrading-mcp-web.onrender.com/mcp` |
| Transport | Streamable HTTP (stateless), JSON-RPC 2.0 |
| Server card (public) | `https://opentrading-mcp-web.onrender.com/.well-known/mcp.json` |
| Health (public) | `https://opentrading-mcp-web.onrender.com/healthz` (liveness) · `/readyz` (Redis/Postgres/worker; `?deep=1` thêm upstream, `?full=1`/`?deep=1` cần token) |
| Tools | 175 (176 khi có websearch key), single full surface, client tự lọc |
| Deploy | Render chạy `serve --http` full surface (xem `Dockerfile` CMD) |
| Prompts | 6 workflows: `morning_briefing`, `ticker_analysis`, `pre_earnings`, `sector_rotation`, `ai_detect`, `risk_check` |
| Quy tắc dùng | Rate-limit 120 req/phút/IP; quota 1000 calls/ngày/user (team token bypass quota) |
| Thời gian | Ngày thị trường theo giờ VN (+07:00); timestamp hệ thống UTC |

### Cách 2 — stdio local (dev, không cần token)

```bash
uvx opentrading-mcp serve                     # 175 tools full
uvx opentrading-mcp serve --preset all        # deprecated alias, vẫn chạy
```

File config mẫu local trong `configs/`: `opencode.jsonc`, `claude.mcp.json`,
`cursor.mcp.json`, `antigravity.mcp.json`, `codex.toml`.

### Xử lý sự cố

| Triệu chứng | Nguyên nhân | Cách xử lý |
|---|---|---|
| `authentication_failed` / 401 | Thiếu/sai Bearer token | Thêm header `Authorization: Bearer <TEAM_TOKEN>` |
| 429 + `Retry-After` | Vượt rate-limit hoặc hết quota ngày | Chờ theo header, giảm tần suất |
| 503 `server_busy` + `Retry-After` | Server quá tải (≥ `MCP_QUEUE_SHED` call đang chờ/chạy); chỉ chặn `tools/call` | Call chưa chạy, an toàn để gọi lại sau `retry_after` giây |
| `availability: "unavailable"` + warnings | Upstream chết/thiếu worker (vd WS trio cần worker local) | Đọc `reason`, `retryable`, `retry_after_s`, `alternatives` (nếu có) và `warnings`; `isError` vẫn là `false` |
| `availability: "empty"` | Query hợp lệ nhưng không có rows (vd IPO rỗng) | Đúng bản chất, không phải lỗi |
| Cold start 20–40s | Render free-tier sleep | `/healthz` chỉ đánh thức instance (liveness, không I/O); vnstock được import nền ngay khi process khởi động. Kiểm tra Redis/Postgres: `/readyz` |
| Thời gian | Ngày thị trường (nến, snapshot, cycle) theo giờ VN; timestamp hệ thống UTC |
| Chi tiết đầy đủ | Kiến trúc, bảo mật, DB, clients | `docs/architecture-review-2026-09-30.md` |
| Bảng 175 tools + 6 workflows | Params, mô tả TV, sample live, verdicts | `docs/tools-review-2026-09-24.md` |
| **Thiết kế 22 skills cho harness** | Spec build skills (workflow + budget + acceptance) | `docs/skills-design-for-harness.md` |


## Giấy phép

Mã nguồn repo này theo giấy phép MIT — xem [LICENSE](LICENSE). Giấy phép này chỉ áp
dụng cho mã của repo; các gói phụ thuộc (`vnstock`, `vnstock-oapi`, `vnstock-quant`,
`yfinance`, dữ liệu từ SSI/DNSE/Vietstock/SBV…) giữ điều khoản riêng của chúng, và
việc dùng dữ liệu thị trường vẫn phải tuân theo điều khoản của nguồn.
