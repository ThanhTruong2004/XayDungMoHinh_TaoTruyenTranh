# Xây dựng mô hình tạo truyện tranh

Web demo tạo **trang truyện tranh 4-10 khung (lưới 2 cột)** tự động bằng API miễn phí, đóng gói hoàn toàn bằng **Docker**. Chỉ cần Docker (Docker Desktop trên Windows/macOS hoặc Docker Engine trên Linux) — **không cần cài Python, không cần GPU, không cần mở WSL**.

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
| `.env.example` | Mẫu biến môi trường (copy thành `.env` rồi dán key) |
| `.env` | Nơi bạn dán API key (đã nằm trong `.gitignore` và `.dockerignore`, không đưa lên git) |
| `.gitignore` / `.dockerignore` | Chặn `.env`, cache Python, log khỏi git và build context |
| `requirements.txt` | Thư viện Python đã ghim đúng phiên bản đang chạy ổn định |

## Cần chuẩn bị những gì?

| Thành phần | Yêu cầu |
|---|---|
| Hệ điều hành | Windows 10/11 64-bit, macOS 12+ hoặc Linux 64-bit. Riêng Windows cần bật ảo hóa (Virtualization) trong BIOS/UEFI nếu Docker Desktop yêu cầu. |
| Docker | **Docker Desktop** (Windows/macOS) hoặc **Docker Engine + Docker Compose v2** (Linux). Kiểm tra bằng `docker --version` và `docker compose version`. Trên Windows, cài Docker Desktop với thiết lập mặc định rồi chạy lệnh trực tiếp trong **PowerShell / CMD** — không cần mở WSL hay cài Ubuntu trong WSL. |
| Tài nguyên | Khoảng **3 GB ổ đĩa trống** (image ~740 MB + cache lúc build), RAM 4 GB trở lên (khuyến nghị 8 GB), CPU thường. **Không cần GPU.** |
| Internet | Cần khi build lần đầu (tải base image `python:3.11-slim`, thư viện pip, font DejaVu) và mỗi lần tạo truyện (gọi Gemini + Pollinations.ai + font Google Fonts). |
| API key | Một **Gemini API key miễn phí** lấy tại [Google AI Studio](https://aistudio.google.com/apikey), thuộc project đủ điều kiện dùng free tier. Tùy chọn: `POLLINATIONS_API_KEY` (đăng ký tại [enter.pollinations.ai](https://enter.pollinations.ai)) nếu muốn bỏ giới hạn 1 ảnh / 45 giây. |
| Cổng mạng | Cổng **8000** đang trống trên máy. |
| Trình duyệt | Chrome, Edge, Firefox hoặc Safari bản mới. |
| Git (tùy chọn) | Cần nếu muốn `git clone`; không có Git thì tải file ZIP từ GitHub rồi giải nén cũng được. |

## Chạy web (Cách B — dùng file `.env`)

### Bước 1. Cài và bật Docker

- **Windows / macOS:** tải và cài [Docker Desktop](https://www.docker.com/products/docker-desktop/), mở ứng dụng lên và chờ đến khi Docker báo **Engine running** (biểu tượng cá voi ở khay hệ thống không còn dấu đỏ/xoay). Không cần mở WSL; mọi lệnh bên dưới gõ trực tiếp trong PowerShell (Windows) hoặc Terminal (macOS/Linux).
- **Linux:** cài Docker Engine và plugin `docker compose` theo hướng dẫn của Docker, bật dịch vụ Docker (`sudo systemctl enable --now docker`) và thêm user vào nhóm `docker` nếu muốn chạy không cần `sudo`.

Kiểm tra Docker đã sẵn sàng:

```powershell
docker --version
docker compose version
```

Nếu một trong hai lệnh báo lỗi, hãy cài/bật Docker Desktop rồi **mở lại terminal** trước khi làm tiếp.

### Bước 2. Lấy mã nguồn

```powershell
git clone https://github.com/ThanhTruong2004/XayDungMoHinh_TaoTruyenTranh.git
cd XayDungMoHinh_TaoTruyenTranh
```

Không dùng Git thì vào trang GitHub → **Code → Download ZIP**, giải nén, mở PowerShell/Terminal ngay trong thư mục vừa giải nén.

### Bước 3. Tạo `.env` và dán API key

1. Lấy key miễn phí tại [Google AI Studio](https://aistudio.google.com/apikey) (bấm **Create API key**).
2. Tại thư mục dự án, tạo file `.env` từ `.env.example`:

   **PowerShell (Windows):**
   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```
   **CMD (Windows):**
   ```cmd
   copy .env.example .env
   notepad .env
   ```
   **macOS / Linux:**
   ```bash
   cp .env.example .env
   nano .env
   ```

3. Thay dòng mẫu:

   ```env
   GEMINI_API_KEY=your_gemini_api_key_here
   ```

   thành:

   ```env
   GEMINI_API_KEY=api_key_cua_ban
   ```

   Lưu file lại. Không đặt dấu ngoặc kép, không để khoảng trắng thừa quanh dấu `=`. Muốn bỏ giới hạn 45 giây/ảnh của Pollinations thì bỏ dấu `#` và điền thêm dòng `POLLINATIONS_API_KEY=...` (không bắt buộc).

> `.env` đã nằm trong `.gitignore` và `.dockerignore` nên không bị đẩy lên GitHub và không bị copy vào Docker image. Tuyệt đối không commit, không chia sẻ công khai file này.

### Bước 4. Build và chạy

```powershell
docker compose up --build -d
```

- Lần đầu sẽ build image (tải Python base, thư viện, font DejaVu), mất vài phút tùy mạng. Các lần sau chạy lại gần như tức thì.
- `-d` để container chạy nền. Muốn thấy log trực tiếp thì bỏ `-d` (Ctrl+C để dừng).
- Kiểm tra container đang chạy:

  ```powershell
  docker compose ps
  docker compose logs --tail=50 comic-web
  ```

- Nếu muốn xem log liên tục (Ctrl+C chỉ thoát xem log, container vẫn chạy):

  ```powershell
  docker compose logs -f comic-web
  ```

### Bước 5. Truy cập và sử dụng

Mở trình duyệt tại:

**http://localhost:8000**

Nhập ý tưởng tiếng Việt, chọn phong cách vẽ, kéo **Số khung tranh** từ 4 đến 10 (mặc định 4), nhấn **Tạo truyện tranh**, sau đó:

- Xem và tải ảnh **Trang truyện hoàn chỉnh (lưới 2 cột)** (nút tải xuống / xem toàn màn hình ở góc ảnh).
- Mở mục **Kịch bản JSON do AI sinh ra** (đang thu gọn để trang truyện là trung tâm) để xem và sao chép kịch bản.
- Ô **Trạng thái** cập nhật tiến trình (sinh kịch bản → vẽ ảnh từng khung → ghép trang). Lần đầu sinh 4 khung mất khoảng 2,5-3 phút, 10 khung khoảng 7-8 phút do Pollinations giới hạn miễn phí 1 ảnh / 45 giây. Job chạy nền trên server nên đóng tab, F5 hay mất mạng tạm thời vẫn không mất kết quả.

### Giao diện

Giao diện theo phong cách **"Xưởng truyện tranh"** — bản in zine giấy ngà, chữ đen, điểm nhấn đỏ son, luôn ở tông sáng bất kể trình duyệt đang bật dark mode:

- Hai thẻ viền mực có bóng đổ lệch: **01 Đặt đề bài** (ý tưởng, phong cách, số khung, ví dụ gợi ý bấm nhanh) và **02 Trang truyện** (dải trạng thái nền mực, khung tranh, mục JSON thu gọn).
- Font tải từ Google Fonts (`Lora`, `Be Vietnam Pro`, `IBM Plex Mono`); nếu offline sẽ tự lùi về font hệ thống, không ảnh hưởng chức năng.
- Liên kết **Lịch sử chạy ↗** ở chân trang mở trang lịch sử của Gradio (`/gradio_api/runs`).
- Trước khi tạo truyện, khung kết quả là placeholder chấm bi; trong lúc chạy, dải trạng thái cập nhật tiến trình; xong sẽ hiện ảnh và JSON.

## Quản lý web sau khi chạy

| Việc cần làm | Lệnh |
|---|---|
| Dừng web | `docker compose down` |
| Bật lại web (sau khi restart máy, sau khi tắt Docker Desktop) | `docker compose up -d` |
| Cập nhật code mới từ GitHub | `git pull` rồi `docker compose up --build -d` |
| Xem log gần đây | `docker compose logs --tail=100 comic-web` |
| Sửa `.env` (đổi key, thêm `POLLINATIONS_API_KEY`) | sửa file rồi chạy `docker compose up -d` (Compose tự tạo lại container) |
| Xóa image của dự án để build sạch | `docker compose down --rmi local` rồi `docker compose up --build -d` |

> Sau khi khởi động lại máy, Docker Desktop có thể chưa chạy. Hãy mở Docker Desktop trước, chờ Engine running, rồi chạy `docker compose up -d` trong thư mục dự án.

### Đổi cổng / mở cho máy khác trong LAN

Mặc định `docker-compose.yml` bind `127.0.0.1:8000:8000` — chỉ máy đang chạy truy cập được (an toàn vì app chưa có đăng nhập).

- Đổi cổng trên chính máy đó (ví dụ 8080): sửa thành `"127.0.0.1:8080:8000"`, chạy `docker compose up -d`, rồi mở `http://localhost:8080`.
- Muốn thiết bị khác trong LAN vào được: sửa thành `"8000:8000"`, chạy `docker compose up -d` và truy cập bằng IP máy chạy. Hãy nhớ ứng dụng **chưa có đăng nhập** nên chỉ nên mở trong mạng tin cậy.

## Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| `docker: command not found` / `'docker' is not recognized` | Chưa cài Docker Desktop hoặc terminal chưa nhận PATH. Cài Docker Desktop, mở lên, rồi **mở terminal mới** và thử lại. |
| `Cannot connect to the Docker daemon` / `error during connect` / `pipe/dockerDesktopLinuxEngine` | Docker Desktop chưa bật xong. Mở Docker Desktop, chờ báo Engine running rồi chạy lại lệnh. Trên Linux kiểm tra `sudo systemctl status docker`. |
| `port 8000 already in use` / `bind: address already in use` | Cổng 8000 đang bị ứng dụng khác chiếm. Tắt ứng dụng đó hoặc đổi cổng như mục trên. |
| `ERR_CONNECTION_REFUSED` tại `localhost:8000` | Kiểm tra `docker compose ps` xem container có `Up` không; xem `docker compose logs --tail=100 comic-web`; thử `http://127.0.0.1:8000`. Nếu container chưa chạy, chạy `docker compose up -d`. |
| Web mở được nhưng báo thiếu `GEMINI_API_KEY` | Chưa có `.env`, sai tên biến, còn dấu ngoặc kép/khoảng trắng thừa, hoặc chưa tạo lại container. Sửa `.env` rồi chạy `docker compose up -d` (hoặc `docker compose down` rồi `up -d`). |
| Lỗi `The Gemini API free tier is not available for this project` (403) | API key thuộc project chưa đủ điều kiện dùng bậc miễn phí. Tạo key mới từ project cá nhân trong Google AI Studio hoặc bật billing. |
| Gemini báo 404 với `gemini-2.5-flash` | Ứng dụng đã tự fallback sang `gemini-3.5-flash-lite`; nếu vẫn lỗi, xem log để biết chi tiết (log đã che API key). |
| Pollinations báo `402 FREE_LIMIT` hoặc ảnh rất chậm | Giới hạn miễn phí hiện tại là 1 ảnh / 45 giây / network; ứng dụng tự xếp hàng ~46 giây/khung nên không lỗi, chỉ chậm (4 khung ~2,5-3 phút, 10 khung ~7-8 phút). Có thể thêm `POLLINATIONS_API_KEY` vào `.env` để nhanh hơn. |
| Build lần đầu bị lỗi mạng giữa chừng | Kiểm tra internet/proxy/VPN rồi chạy lại `docker compose build` hoặc `docker compose up --build -d`; Docker sẽ dùng lại các layer đã tải xong. |
| Muốn xem lỗi chi tiết | `docker compose logs -f comic-web` — log được che (`***`) mọi giá trị `GEMINI_API_KEY` / `POLLINATIONS_API_KEY`. |

## Lưu ý an toàn

- **Không có API key trong mã nguồn.** Key chỉ nằm trong `.env` (hoặc biến môi trường lúc chạy); `.env` đã được `.gitignore` và `.dockerignore` loại trừ nên không vào git và không vào Docker image. Không bao giờ commit `.env` hay dán key thật vào file được theo dõi bởi git, đặc biệt repo đang public. Nếu key từng bị lộ, hãy thu hồi và tạo key mới trong Google AI Studio.
- Log container được che (`***`) mọi giá trị `GEMINI_API_KEY` / `POLLINATIONS_API_KEY` trong message, tham số và cả traceback; lỗi trả về trình duyệt cũng được che và rút gọn. `show_error=False` nên traceback nội bộ không hiển thị trên web.
- **Chưa có đăng nhập/phân quyền.** Mặc định web chỉ bind `127.0.0.1`. Nếu mở ra LAN hoặc internet, bất kỳ ai vào được cũng có thể tạo truyện và tiêu hạn mức API key của bạn → chỉ nên demo nội bộ, không đưa thẳng ra internet công khai khi chưa có auth/HTTPS/reverse proxy.
- Kết quả tác vụ chỉ lưu trong RAM (~30 phút) và dùng chung một job mới nhất cho mọi tab; restart container sẽ mất job đang chạy. "Lịch sử chạy" lưu phía trình duyệt, không có database.
- Ứng dụng gọi hai dịch vụ miễn phí bên thứ ba (Gemini, Pollinations.ai): chính sách, hạn mức, tên model hoặc watermark có thể thay đổi ngoài tầm kiểm soát. Web có thể dùng font từ Google Fonts; nếu offline sẽ lùi về font hệ thống.

## Lưu ý

- Chưa điền key thật thì web vẫn mở nhưng khi bấm tạo truyện sẽ báo lỗi tiếng Việt rõ ràng về việc thiếu `GEMINI_API_KEY`.
- Nếu Pollinations.ai chậm hoặc lỗi mạng, ứng dụng tự retry tối đa 2 lần cho mỗi khung rồi báo lỗi khung nào bị lỗi.
- Không cần GPU; toàn bộ xử lý AI diễn ra qua API trực tuyến.
- Khi bấm **Tạo truyện tranh**, tác vụ được đẩy sang **thread nền** và trả kết quả về ngay, còn trình duyệt tự hỏi trạng thái mỗi 2 giây (`gr.Timer`, request ngắn) thay vì giữ một kết nối dài 3-8 phút. Nhờ vậy khi tab bị ngủ, mất mạng tạm thời hay F5 giữa chừng, job vẫn chạy tiếp trên server và kết quả vẫn tự hiện lại khi tab hoạt động. Lỗi chi tiết ghi ra `docker compose logs` (đã che API key).
- Image Docker chiếm khoảng 740 MB; lần build đầu cần internet để tải base image, font DejaVu và thư viện Python (đã ghim phiên bản trong `requirements.txt`).
