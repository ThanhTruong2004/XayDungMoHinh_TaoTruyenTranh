# Xây dựng mô hình tạo truyện tranh

Web demo tạo **trang truyện tranh 4-10 khung (lưới 2 cột)** tự động bằng API miễn phí, chạy bằng Docker trong WSL.

## Pipeline

1. **Kịch bản JSON:** `google-genai` gọi `gemini-2.5-flash` (tự động fallback sang `gemini-3.5-flash-lite` nếu model cũ không còn khả dụng với project mới; tự thử lại tối đa 3 lần khi gặp lỗi tạm thời 5xx/429/timeout/JSON hỏng), trả về mảng đúng `num_panels` object (4-10 khung) gồm `image_prompt` (tiếng Anh, giữ mô tả nhân vật nhất quán giữa các khung, không yêu cầu chữ trong ảnh) và `dialogue` (tiếng Việt, tối đa 15 từ).
2. **Sinh ảnh song song:** dùng `ThreadPoolExecutor(max_workers=3)` gọi `https://image.pollinations.ai/prompt/{encoded_prompt}` với `width=512&height=512&seed=base_seed+i&nologo=true`, gắn prefix phong cách vẽ, retry tối đa 2 lần, timeout 60 giây; khung nào lỗi sẽ được thay bằng placeholder báo lỗi nhỏ.
3. **Ghép trang động:** Pillow ghép lưới 2 cột (`gap=16`), số hàng tự tính theo số khung (4 khung → 2x2, 6 khung → 2x3, 10 khung → 2x5); khung lẻ cuối được căn giữa trên nền xám nhạt. Lời thoại được vẽ trong **bong bóng thoại kiểu truyện tranh** (nền trắng ngà, viền mực, đuôi nhọn, bo góc mượt nhờ vẽ 4x rồi thu nhỏ) đè trực tiếp lên từng khung, dùng font `DejaVuSans-Bold.ttf` (hỗ trợ đầy đủ dấu tiếng Việt), tự co cỡ chữ và xuống dòng theo kích thước bong bóng; bong bóng tự chọn góc ít chi tiết ảnh nhất (theo mật độ cạnh) để hạn chế che nhân vật, và không vẽ nếu lời thoại trống.

## Cấu trúc file

| File | Vai trò |
|---|---|
| `app.py` | Giao diện Gradio ("Xưởng truyện tranh" — theme + CSS + head) + toàn bộ pipeline |
| `Dockerfile` | Image Python 3.11 slim + font DejaVu, chạy bằng user thường (không phải root) |
| `docker-compose.yml` | Chạy web ở `127.0.0.1:8000` (chỉ máy cục bộ) |
| `.env.example` | Mẫu biến môi trường |
| `.env` | Nơi bạn dán API key (đã nằm trong `.gitignore` và `.dockerignore`, không đưa lên git) |
| `.gitignore` / `.dockerignore` | Chặn `.env`, cache Python, log khỏi git và build context |
| `requirements.txt` | Thư viện Python đã ghim đúng phiên bản đang chạy ổn định |

## Chạy web

### 1. Dán API key

Lấy API key miễn phí tại [Google AI Studio](https://aistudio.google.com/apikey), sau đó mở file `.env` và thay dòng mẫu:

```env
GEMINI_API_KEY=your_gemini_api_key_here
```

thành:

```env
GEMINI_API_KEY=api_key_cua_ban
```

> Không đặt dấu ngoặc kép, không để khoảng trắng thừa. Không chia sẻ hoặc commit file `.env`.

### 2. Chạy bằng Docker trong WSL

Mở PowerShell và chạy:

```powershell
wsl -d CTF-Ubuntu -- bash -lc "cd /mnt/d/CTF-TIME/XayDungMoHinh_TaoTruyenTranh && docker compose up --build"
```

Muốn chạy nền thì thêm `-d`:

```powershell
wsl -d CTF-Ubuntu -- bash -lc "cd /mnt/d/CTF-TIME/XayDungMoHinh_TaoTruyenTranh && docker compose up --build -d"
```

Lần đầu sẽ build image (tải Python base + thư viện + font DejaVu), mất vài phút.

### 3. Truy cập

Mở trình duyệt tại:

**http://localhost:8000**

Nhập ý tưởng tiếng Việt, chọn phong cách vẽ, kéo **Số khung tranh** từ 4 đến 10 (mặc định 4), nhấn **Tạo truyện tranh**, sau đó:
- Xem và tải ảnh **Trang truyện hoàn chỉnh (lưới 2 cột)** (nút tải xuống / xem toàn màn hình ở góc ảnh).
- Mở mục **Kịch bản JSON do AI sinh ra** (đang thu gọn để trang truyện là trung tâm) để xem và sao chép kịch bản.

### Giao diện

Giao diện theo phong cách **"Xưởng truyện tranh"** — bản in zine giấy ngà, chữ đen, điểm nhấn đỏ son, luôn ở tông sáng bất kể trình duyệt đang bật dark mode:
- Hai thẻ viền mực có bóng đổ lệch: **01 Đặt đề bài** (ý tưởng, phong cách, số khung, ví dụ gợi ý bấm nhanh) và **02 Trang truyện** (dải trạng thái nền mực, khung tranh, mục JSON thu gọn).
- Font tải từ Google Fonts (`Lora`, `Be Vietnam Pro`, `IBM Plex Mono`); nếu offline sẽ tự lùi về font hệ thống, không ảnh hưởng chức năng.
- Liên kết **Lịch sử chạy ↗** ở chân trang mở trang lịch sử của Gradio (`/gradio_api/runs`).
- Trước khi tạo truyện, khung kết quả là placeholder chấm bi; trong lúc chạy, dải trạng thái cập nhật tiến trình; xong sẽ hiện ảnh và JSON.

### Dừng web

```powershell
wsl -d CTF-Ubuntu -- bash -lc "cd /mnt/d/CTF-TIME/XayDungMoHinh_TaoTruyenTranh && docker compose down"
```

### Chạy trên máy khác

1. Clone repo (hoặc copy thư mục dự án **trừ `.env`**) sang máy mới. Không cần cài Python hay GPU, chỉ cần Docker + Docker Compose (Windows dùng WSL2 + Docker Engine như trên hoặc Docker Desktop; Linux/macOS dùng Docker Engine/Desktop).
2. Cung cấp `GEMINI_API_KEY` theo **một trong hai cách** (key thuộc tài khoản/project có bật free tier):
   - **Cách A (khuyến nghị):** tạo file `.env` từ `.env.example` rồi dán key vào:
     ```bash
     cp .env.example .env
     # sửa .env: GEMINI_API_KEY=key_cua_ban
     ```
   - **Cách B (một dòng lệnh, không tạo file):** truyền biến môi trường trực tiếp:
     ```powershell
     $env:GEMINI_API_KEY="key_cua_ban"; docker compose up --build -d
     ```
     ```bash
     GEMINI_API_KEY="key_cua_ban" docker compose up --build -d
     ```
   > Tuyệt đối **không** dán key thật vào `docker-compose.yml`, `Dockerfile`, `app.py`, `.env.example` hay bất kỳ file nào được commit — repo này đang public nên key sẽ bị lộ ngay.
3. Mở `http://localhost:8000`. Lần build đầu cần internet để tải base image, font DejaVu và thư viện; image chiếm ~740 MB (nên chừa 2–3 GB disk).
4. Nếu máy mới dùng WSL và web tự tắt khi để lâu, xem mục `instanceIdleTimeout` bên dưới. Sau khi khởi động lại máy cần chạy lại `docker compose up -d`.

> Cổng mặc định chỉ bind `127.0.0.1` (chỉ máy đang chạy truy cập được). Muốn thiết bị khác trong LAN vào được thì sửa `docker-compose.yml` thành `"8000:8000"`, nhưng hãy nhớ ứng dụng **chưa có đăng nhập**.

## Lưu ý an toàn

- **Không có API key trong mã nguồn.** Key chỉ truyền lúc chạy qua `.env` hoặc biến môi trường; `.env` đã được `.gitignore` và `.dockerignore` loại trừ nên không vào git và không vào Docker image. Không bao giờ commit `.env` hay dán key thật vào file được theo dõi bởi git, đặc biệt repo đang public. Nếu key từng bị lộ, hãy thu hồi và tạo key mới trong Google AI Studio.
- Log container được che (`***`) mọi giá trị `GEMINI_API_KEY` / `POLLINATIONS_API_KEY` trong message, tham số và cả traceback; lỗi trả về trình duyệt cũng được che và rút gọn. `show_error=False` nên traceback nội bộ không hiển thị trên web.
- **Chưa có đăng nhập/phân quyền.** Mặc định web chỉ bind `127.0.0.1`. Nếu mở ra LAN hoặc internet, bất kỳ ai vào được cũng có thể tạo truyện và tiêu hạn mức API key của bạn → chỉ nên demo nội bộ, không đưa thẳng ra internet công khai khi chưa có auth/HTTPS/reverse proxy.
- Kết quả tác vụ chỉ lưu trong RAM (~30 phút) và dùng chung một job mới nhất cho mọi tab; restart container sẽ mất job đang chạy. "Lịch sử chạy" lưu phía trình duyệt, không có database.
- Ứng dụng gọi hai dịch vụ miễn phí bên thứ ba (Gemini, Pollinations.ai): chính sách, hạn mức, tên model hoặc watermark có thể thay đổi ngoài tầm kiểm soát. Web có thể dùng font từ Google Fonts; nếu offline sẽ lùi về font hệ thống.

## Lưu ý

- Chưa điền key thật thì web vẫn mở nhưng khi bấm tạo truyện sẽ báo lỗi tiếng Việt rõ ràng về việc thiếu `GEMINI_API_KEY`.
- Nếu Pollinations.ai chậm hoặc lỗi mạng, ứng dụng tự retry tối đa 2 lần cho mỗi khung rồi báo lỗi khung nào bị lỗi.
- Pollinations.ai miễn phí hiện giới hạn **1 ảnh / 45 giây / network** (HTTP 402 `FREE_LIMIT`). Ứng dụng tự xếp hàng các khung cách nhau ~46 giây để không bị lỗi: 4 khung mất khoảng 2,5-3 phút, 10 khung khoảng 7-8 phút. Nếu có API key Pollinations (đăng ký tại https://enter.pollinations.ai), thêm dòng `POLLINATIONS_API_KEY=...` vào `.env` để bỏ giới hạn và sinh song song nhanh hơn (không bắt buộc).
- Nếu gặp lỗi 403 `The Gemini API free tier is not available for this project`, API key đang thuộc project chưa đủ điều kiện dùng bậc miễn phí; hãy tạo key mới từ project cá nhân trong Google AI Studio hoặc bật billing.
- Không cần GPU; toàn bộ xử lý AI diễn ra qua API trực tuyến.
- Khi bấm **Tạo truyện tranh**, tác vụ được đẩy sang **thread nền** và trả kết quả về ngay, còn trình duyệt tự hỏi trạng thái mỗi 2 giây (`gr.Timer`, request ngắn) thay vì giữ một kết nối dài 3-8 phút. Nhờ vậy khi tab bị ngủ, mất mạng tạm thời hay F5 giữa chừng, job vẫn chạy tiếp trên server và kết quả vẫn tự hiện lại khi tab hoạt động. Ô **Trạng thái** hiển thị tiến trình (đang sinh kịch bản → đang vẽ ảnh x/y khung → ghép trang), báo ✅ thời gian hoặc ❌ lý do lỗi tiếng Việt; lỗi chi tiết ghi ra `docker compose logs` (đã che API key).
- Nếu trình duyệt báo **`ERR_CONNECTION_REFUSED`** tại `localhost:8000`: WSL 2 có thể đã tự tắt khi không còn phiên WSL nào (mặc định khá nhanh), kéo theo container Docker dừng. Cách khắc phục lâu dài: thêm vào `%USERPROFILE%\.wslconfig`:
  ```ini
  [general]
  instanceIdleTimeout=-1
  ```
  sau đó chạy `wsl --shutdown`, rồi chạy lại lệnh `docker compose up -d` ở trên. Kiểm tra bằng `wsl -l -v` (phải hiện `Running`) và thử `http://127.0.0.1:8000` nếu `localhost` vẫn lỗi. Sau khi khởi động lại máy, cần chạy lại lệnh `docker compose up -d` một lần để bật web.
