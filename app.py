"""Ứng dụng demo tạo trang truyện tranh động 4-10 khung (lưới 2 cột) bằng API miễn phí.

Pipeline:
1. Gemini 2.5 Flash (google-genai) sinh kịch bản JSON gồm đúng num_panels khung.
2. Pollinations.ai sinh ảnh song song (tối đa 3 ảnh/lần) theo prompt + phong cách vẽ.
3. Pillow ghép ảnh thành lưới 2 cột (4-10 khung), vẽ lời thoại tiếng Việt trong bong bóng thoại kiểu truyện tranh.
"""

import io
import json
import logging
import math
import os
import random
import re
import textwrap
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import gradio as gr
import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

load_dotenv()


def redact_secrets(text):
    """Che các giá trị API key khỏi chuỗi trước khi ghi log hoặc trả lỗi."""
    text = str(text)
    for env_name in ("GEMINI_API_KEY", "POLLINATIONS_API_KEY"):
        secret = (os.getenv(env_name) or "").strip()
        if len(secret) >= 8:
            text = text.replace(secret, "***")
    return text


class _RedactingFormatter(logging.Formatter):
    """Formatter che API key trong cả message, args và traceback trước khi ghi log."""

    def format(self, record):
        return redact_secrets(super().format(record))


# Logger riêng để lỗi hiện trong `docker compose logs` (không bao giờ ghi API key).
logger = logging.getLogger("comic_app")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(
        _RedactingFormatter("%(asctime)s [%(levelname)s] %(message)s")
    )
    logger.addHandler(_log_handler)
logger.propagate = False


# ---------------------------------------------------------------------------
# Cấu hình chung
# ---------------------------------------------------------------------------
GEMINI_MODEL = "gemini-2.5-flash"
# Với project mới, Google có thể đã ngừng mở gemini-2.5-flash cho người dùng mới;
# tự động fallback sang model Google khuyến nghị thay vì làm hỏng demo.
GEMINI_FALLBACK_MODELS = ["gemini-3.5-flash-lite"]
GEMINI_API_KEY_PLACEHOLDER = "your_gemini_api_key_here"
GEMINI_TIMEOUT_MS = 60_000
GEMINI_MAX_ATTEMPTS = 3  # Tổng số lần thử cho lỗi mạng/503/429/JSON lỗi tạm thời

MIN_PANELS = 4
MAX_PANELS = 10
DEFAULT_PANELS = 4
MAX_WORKERS = 3  # Sinh song song tối đa 3 ảnh/lần bằng ThreadPoolExecutor

POLLINATIONS_URL = "https://image.pollinations.ai/prompt/{prompt}"
FRAME_SIZE = 512
IMAGE_TIMEOUT = 60
MAX_RETRIES = 2  # Số lần thử lại tối đa sau lần gọi đầu tiên (tổng cộng 3 lần)
# Pollinations miễn phí giới hạn 1 ảnh / 45 giây / network (HTTP 402 FREE_LIMIT).
# Hàng đợi toàn cục giúp các luồng không giẫm lên nhau; nếu có POLLINATIONS_API_KEY
# thì bỏ qua giới hạn miễn phí để sinh song song nhanh hơn.
POLLINATIONS_FREE_INTERVAL = 45.0
_POLLINATIONS_LOCK = threading.Lock()
_POLLINATIONS_NEXT_ALLOWED = 0.0

STYLE_CHOICES = [
    "Anime style, clean lines",
    "Western comic book style",
    "Cute chibi watercolor",
    "Manga black and white",
]

# Lưới động 2 cột: gap giữa các khung = 16px, lề ngoài cũng 16px cho cân đối.
GRID_COLS = 2
GRID_GAP = 16
OUTER_MARGIN = 16
PAGE_BACKGROUND = "#ececec"

# Font DejaVuSans được cài từ gói fonts-dejavu-core trong Dockerfile.
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
BORDER_COLOR = "#1a1a1a"
PLACEHOLDER_FONT_SIZE = 18

# Bong bóng thoại kiểu truyện tranh: vẽ đè lên từng khung 512x512, tự căn vừa chữ.
BUBBLE_FONT_SIZES = (22, 20, 18, 16, 14)
BUBBLE_MAX_WIDTH = 396
BUBBLE_MIN_WIDTH = 132
BUBBLE_PAD_X = 22
BUBBLE_PAD_Y = 16
BUBBLE_LINE_SPACING = 4
BUBBLE_MAX_TEXT_HEIGHT = 196
BUBBLE_TAIL_H = 26
BUBBLE_TAIL_HALF_BASE = 13
BUBBLE_MARGIN = 14
BUBBLE_BORDER_WIDTH = 3
BUBBLE_RADIUS = 26
BUBBLE_RENDER_PAD = 4  # viền trong suốt quanh layer để khử răng cưa mượt
BUBBLE_FILL = (255, 253, 248, 255)
BUBBLE_OUTLINE = (23, 21, 18, 255)
BUBBLE_TEXT = "#141210"


def build_system_instruction(num_panels):
    """Tạo system instruction động theo số khung truyện (4-10)."""
    rows = math.ceil(num_panels / GRID_COLS)
    return f"""You are a professional comic strip writer and storyboard artist.
Given a story idea in Vietnamese, create a coherent {num_panels}-panel comic strip read left-to-right, top-to-bottom in a 2-column grid ({rows} rows).
Return ONLY a valid JSON array with exactly {num_panels} objects, in panel order. Each object must have exactly two keys:
1. "image_prompt": a detailed English description of the panel illustration: characters (age, hair, face, clothing, distinctive features), action, expression, setting, camera angle, lighting and composition. You MUST repeat the exact same English character appearance description word-for-word in EVERY ONE of the {num_panels} "image_prompt" values so the characters look identical across the entire story. Do NOT ask for any text, letters, words, speech bubbles, captions, signs, logos or watermarks inside the image.
2. "dialogue": a short Vietnamese line of dialogue or narration for this panel, 15 words maximum.
Story structure: panel 1 introduces the characters and setting, the middle panels develop the action or conflict, and the final panel gives a clear ending. Keep the story wholesome and self-contained. Do not output markdown, code fences, comments or any explanation outside the JSON array."""


# ---------------------------------------------------------------------------
# Bước 1: Sinh kịch bản JSON bằng Gemini API
# ---------------------------------------------------------------------------
def get_api_key():
    """Đọc GEMINI_API_KEY từ biến môi trường (được nạp từ .env)."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == GEMINI_API_KEY_PLACEHOLDER:
        raise gr.Error(
            "Thiếu GEMINI_API_KEY. Hãy dán API key Gemini của bạn vào file .env "
            "(dòng GEMINI_API_KEY=...) rồi khởi động lại ứng dụng."
        )
    return api_key


def strip_code_fences(text):
    """Bỏ khối ```json ... ``` nếu model lỡ bọc kết quả trong markdown."""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def parse_script(raw_text, expected_panels):
    """Chuẩn hóa và kiểm tra kịch bản JSON trả về từ Gemini."""
    if not raw_text or not raw_text.strip():
        raise ValueError("Gemini không trả về nội dung kịch bản.")

    cleaned = strip_code_fences(raw_text)
    data = None
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        # Cố gắng tách mảng JSON nếu model trả kèm lời dẫn ngoài mảng.
        start, end = cleaned.find("["), cleaned.rfind("]")
        if start != -1 and end > start:
            try:
                data = json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                data = None
        if data is None:
            raise ValueError("Kịch bản AI trả về không phải JSON hợp lệ.")

    # Chấp nhận trường hợp model bọc mảng trong object như {"panels": [...]}.
    if isinstance(data, dict):
        for key in ("panels", "script", "frames", "story"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            list_values = [value for value in data.values() if isinstance(value, list)]
            if len(list_values) == 1:
                data = list_values[0]

    if not isinstance(data, list) or len(data) != expected_panels:
        raise ValueError(
            f"Kịch bản phải là mảng JSON gồm đúng {expected_panels} khung truyện."
        )

    panels = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Khung {index} không phải là object JSON.")

        image_prompt = str(item.get("image_prompt", "")).strip()
        dialogue = " ".join(str(item.get("dialogue", "")).split())

        if not image_prompt:
            raise ValueError(f"Khung {index} thiếu mô tả hình ảnh (image_prompt).")
        if not dialogue:
            raise ValueError(f"Khung {index} thiếu lời thoại (dialogue).")

        # Chỉ dùng đúng 2 trường theo yêu cầu đề tài.
        panels.append(
            {
                "image_prompt": image_prompt,
                # Khóa cứng tối đa 15 từ để tránh model trả lời dài.
                "dialogue": " ".join(dialogue.split()[:15]),
            }
        )
    return panels


def generate_script(idea, style, api_key, num_panels=DEFAULT_PANELS):
    """Gọi Gemini 2.5 Flash để sinh kịch bản đúng num_panels khung dạng JSON."""
    user_prompt = (
        f"Ý tưởng câu chuyện (tiếng Việt): {idea}\n"
        f"Phong cách hình ảnh: {style}\n"
        f"Hãy sáng tác truyện tranh {num_panels} khung theo đúng định dạng JSON đã yêu cầu. "
        f"Chỉ trả về một JSON array gồm đúng {num_panels} object, mỗi object có đúng 2 khóa: "
        "image_prompt (tiếng Anh, mô tả chi tiết hình ảnh; BẮT BUỘC lặp lại nguyên văn mô tả "
        f"ngoại hình nhân vật giống hệt nhau ở tất cả {num_panels} khung để giữ tính đồng nhất "
        "xuyên suốt truyện, không yêu cầu chữ trong ảnh) và dialogue (tiếng Việt, tối đa 15 từ)."
    )

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
    )
    last_error = None
    for model_name in [GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]:
        for attempt in range(1, GEMINI_MAX_ATTEMPTS + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=build_system_instruction(num_panels),
                        response_mime_type="application/json",
                        temperature=0.8,
                    ),
                )
                raw_text = response.text
                panels = parse_script(raw_text, num_panels)
                if model_name != GEMINI_MODEL or attempt > 1:
                    logger.info(
                        "Sinh kịch bản thành công với model=%s (lần thử %d).",
                        model_name,
                        attempt,
                    )
                return panels
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                lowered = str(exc).lower()
                # Model không còn khả dụng với project mới -> thử model dự phòng.
                if (
                    "404" in lowered
                    or "not_found" in lowered
                    or "no longer available" in lowered
                ):
                    logger.warning(
                        "Model %s không khả dụng với project này (%s); thử model dự phòng.",
                        model_name,
                        type(exc).__name__,
                    )
                    break

                # Lỗi tạm thời (5xx, 429, timeout, mạng, JSON hỏng) -> thử lại vài lần.
                retryable = isinstance(
                    exc, (ValueError, json.JSONDecodeError, requests.RequestException)
                ) or any(
                    token in lowered
                    for token in (
                        "429",
                        "500",
                        "503",
                        "unavailable",
                        "internal",
                        "deadline",
                        "timeout",
                        "timed out",
                        "resource_exhausted",
                        "rate limit",
                        "quota",
                        "connection",
                        "reset",
                    )
                )
                if retryable and attempt < GEMINI_MAX_ATTEMPTS:
                    delay = 2.0 * attempt
                    logger.warning(
                        "Gemini lỗi tạm thời (model=%s, lần %d/%d): %s — thử lại sau %.0fs.",
                        model_name,
                        attempt,
                        GEMINI_MAX_ATTEMPTS,
                        redact_secrets(str(exc))[:300],
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise

    if last_error is not None:
        raise last_error
    raise RuntimeError("Không sinh được kịch bản từ Gemini API.")


# ---------------------------------------------------------------------------
# Bước 2: Sinh từng ảnh bằng Pollinations.ai (miễn phí)
# ---------------------------------------------------------------------------
def build_full_prompt(image_prompt, style):
    """Ghép prefix phong cách vẽ và chặn chữ/logo xuất hiện trong ảnh."""
    return (
        f"{style}. {image_prompt.strip()}. "
        "No text, no letters, no speech bubbles, no captions, no watermark."
    )


def describe_image_error(exc):
    """Tạo thông báo lỗi gọn gàng, tránh in cả URL dài cho người dùng."""
    if isinstance(exc, requests.Timeout):
        return f"hết thời gian chờ ({IMAGE_TIMEOUT} giây)"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"API trả về lỗi HTTP {exc.response.status_code}"
    if isinstance(exc, requests.RequestException):
        return "lỗi kết nối mạng"
    return redact_secrets(str(exc)).strip() or exc.__class__.__name__


def parse_retry_after(response):
    """Đọc header Retry-After (giây) khi Pollinations trả 402 FREE_LIMIT."""
    raw = (response.headers.get("Retry-After") or "").strip()
    try:
        value = float(raw)
        if value > 0:
            return min(value, 120.0)
    except ValueError:
        pass
    return 45.0


def reserve_pollinations_slot():
    """Đặt chỗ trước cho 1 lượt gọi Pollinations miễn phí, trả về số giây cần chờ."""
    global _POLLINATIONS_NEXT_ALLOWED
    with _POLLINATIONS_LOCK:
        now = time.monotonic()
        slot = max(now, _POLLINATIONS_NEXT_ALLOWED)
        _POLLINATIONS_NEXT_ALLOWED = slot + POLLINATIONS_FREE_INTERVAL + 1.0
        return max(0.0, slot - now)


def delay_pollinations_after_402(seconds):
    """Dời lịch gọi tiếp theo nếu Pollinations báo đang bị giới hạn tần suất."""
    global _POLLINATIONS_NEXT_ALLOWED
    with _POLLINATIONS_LOCK:
        _POLLINATIONS_NEXT_ALLOWED = max(
            _POLLINATIONS_NEXT_ALLOWED, time.monotonic() + seconds
        )


def generate_panel_image(image_prompt, style, seed):
    """Gọi Pollinations.ai sinh 1 ảnh 512x512, retry tối đa 2 lần, timeout 60s."""
    full_prompt = build_full_prompt(image_prompt, style)
    encoded_prompt = quote(full_prompt, safe="")
    url = (
        f"{POLLINATIONS_URL.format(prompt=encoded_prompt)}"
        f"?width={FRAME_SIZE}&height={FRAME_SIZE}&seed={seed}&nologo=true"
    )

    pollinations_api_key = os.getenv("POLLINATIONS_API_KEY", "").strip()
    headers = {"User-Agent": "comic-generator-demo/1.0"}
    if pollinations_api_key:
        headers["Authorization"] = f"Bearer {pollinations_api_key}"

    last_error = "không rõ nguyên nhân"
    for attempt in range(MAX_RETRIES + 1):
        if not pollinations_api_key:
            wait_seconds = reserve_pollinations_slot()
            if wait_seconds > 0:
                time.sleep(wait_seconds)

        try:
            response = requests.get(url, timeout=IMAGE_TIMEOUT, headers=headers)

            if response.status_code == 402:
                retry_after = parse_retry_after(response)
                delay_pollinations_after_402(retry_after + 1.0)
                last_error = (
                    f"Pollinations giới hạn tần suất miễn phí, cần chờ thêm "
                    f"~{retry_after:.0f} giây"
                )
                if attempt < MAX_RETRIES:
                    continue
                break

            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "")
            if not content_type.startswith("image/"):
                raise ValueError(
                    f"API trả về dữ liệu không phải ảnh (Content-Type: {content_type or 'trống'})"
                )

            image = Image.open(io.BytesIO(response.content))
            image.load()
            return image.convert("RGB")
        except Exception as exc:  # noqa: BLE001 - cần bắt mọi lỗi để retry
            last_error = describe_image_error(exc)
            if attempt < MAX_RETRIES:
                time.sleep(2)

    raise RuntimeError(
        f"Pollinations.ai không tạo được ảnh sau {MAX_RETRIES + 1} lần thử "
        f"({last_error})."
    )


# ---------------------------------------------------------------------------
# Bước 3: Ghép lưới động 2 cột + bong bóng lời thoại kiểu truyện tranh
# ---------------------------------------------------------------------------
def load_font(size, bold=False):
    """Nạp font DejaVuSans (thường/đậm) ở kích thước bất kỳ để hiển thị đúng tiếng Việt."""
    candidates = [FONT_BOLD_PATH, FONT_PATH] if bold else [FONT_PATH]
    candidates += [
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        "DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            if path.startswith("/") and not os.path.exists(path):
                continue
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise RuntimeError(
        "Không tìm thấy font DejaVuSans.ttf. Hãy kiểm tra gói fonts-dejavu-core "
        "đã được cài trong Docker."
    )


def _split_long_word(draw, word, font, max_width):
    """Cắt một từ quá dài thành nhiều đoạn vừa bề ngang bong bóng."""
    parts = []
    chunk = ""
    for char in word:
        if chunk and draw.textlength(chunk + char, font=font) > max_width:
            parts.append(chunk)
            chunk = char
        else:
            chunk += char
    if chunk:
        parts.append(chunk)
    return parts


def _wrap_bubble_lines(draw, text, font, max_width):
    """Xuống dòng lời thoại theo bề ngang đo thực tế của font (hỗ trợ tiếng Việt)."""
    lines = []
    for paragraph in (text or "").splitlines():
        words = paragraph.split()
        if not words:
            continue
        current = ""
        for word in words:
            if draw.textlength(word, font=font) > max_width:
                pieces = _split_long_word(draw, word, font, max_width)
            else:
                pieces = [word]
            for piece in pieces:
                if not current:
                    current = piece
                elif draw.textlength(f"{current} {piece}", font=font) <= max_width:
                    current = f"{current} {piece}"
                else:
                    lines.append(current)
                    current = piece
        if current:
            lines.append(current)
    return lines


def layout_speech_bubble(draw, dialogue):
    """Chọn cỡ chữ, dòng chữ và kích thước bong bóng lời thoại cho một khung."""
    text = " ".join((dialogue or "").split())
    if not text:
        return None

    max_inner_width = BUBBLE_MAX_WIDTH - 2 * BUBBLE_PAD_X
    chosen = None
    for size in BUBBLE_FONT_SIZES:
        font = load_font(size, bold=True)
        lines = _wrap_bubble_lines(draw, text, font, max_inner_width)
        if not lines:
            return None
        ascent, descent = font.getmetrics()
        line_height = ascent + descent
        text_height = (
            len(lines) * line_height + (len(lines) - 1) * BUBBLE_LINE_SPACING
        )
        max_line_width = max(draw.textlength(line, font=font) for line in lines)
        chosen = (font, lines, line_height, max_line_width, text_height)
        if text_height <= BUBBLE_MAX_TEXT_HEIGHT and max_line_width <= max_inner_width:
            break

    font, lines, line_height, max_line_width, text_height = chosen
    width = int(math.ceil(max_line_width)) + 2 * BUBBLE_PAD_X
    width = max(BUBBLE_MIN_WIDTH, min(BUBBLE_MAX_WIDTH, width))
    height = text_height + 2 * BUBBLE_PAD_Y
    return {
        "font": font,
        "lines": lines,
        "line_height": line_height,
        "width": width,
        "height": height,
    }


def _region_edge_energy(edges, box):
    """Độ 'rối' của vùng ảnh: cạnh càng nhiều càng dễ che chi tiết quan trọng."""
    x0, y0, x1, y1 = box
    x0 = max(0, min(FRAME_SIZE, x0))
    y0 = max(0, min(FRAME_SIZE, y0))
    x1 = max(0, min(FRAME_SIZE, x1))
    y1 = max(0, min(FRAME_SIZE, y1))
    if x1 <= x0 or y1 <= y0:
        return float("inf")
    return ImageStat.Stat(edges.crop((x0, y0, x1, y1))).mean[0]


def _render_bubble_layer(width, height, tail_side, tail_center, tail_dx):
    """Vẽ bong bóng + đuôi ở 4x rồi thu nhỏ để viền mượt, khử răng cưa.

    tail_side = "down": bong bóng ở nửa trên, đuôi chĩa xuống.
    tail_side = "up":   bong bóng ở nửa dưới, đuôi chĩa lên.
    """
    scale = 4
    pad = BUBBLE_RENDER_PAD
    tail_h = BUBBLE_TAIL_H
    layer_w = width + 2 * pad
    layer_h = height + tail_h + 2 * pad
    big = Image.new("RGBA", (layer_w * scale, layer_h * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    stroke = BUBBLE_BORDER_WIDTH * scale

    body_top = pad if tail_side == "down" else pad + tail_h
    body_bottom = body_top + height
    radius = min(BUBBLE_RADIUS, height // 2, width // 2)
    draw.rounded_rectangle(
        [pad * scale, body_top * scale, (pad + width) * scale, body_bottom * scale],
        radius=radius * scale,
        fill=BUBBLE_FILL,
        outline=BUBBLE_OUTLINE,
        width=stroke,
    )

    tx = pad + tail_center
    base_half = BUBBLE_TAIL_HALF_BASE
    if tail_side == "down":
        base_y = body_bottom - 4
        tip_y = body_bottom + tail_h
        line_start_y = body_bottom - 1
    else:
        base_y = body_top + 4
        tip_y = body_top - tail_h
        line_start_y = body_top + 1
    tip_x = tx + tail_dx

    # Tô kín phần đuôi đè lên viền thân để tạo lỗ mở liền mạch...
    draw.polygon(
        [
            ((tx - base_half) * scale, base_y * scale),
            ((tx + base_half) * scale, base_y * scale),
            (tip_x * scale, tip_y * scale),
        ],
        fill=BUBBLE_FILL,
    )
    # ...rồi vẽ 2 cạnh viền của đuôi nối vào viền thân.
    draw.line(
        [((tx - base_half) * scale, line_start_y * scale), (tip_x * scale, tip_y * scale)],
        fill=BUBBLE_OUTLINE,
        width=stroke,
    )
    draw.line(
        [((tx + base_half) * scale, line_start_y * scale), (tip_x * scale, tip_y * scale)],
        fill=BUBBLE_OUTLINE,
        width=stroke,
    )
    return big.resize((layer_w, layer_h), Image.Resampling.LANCZOS)


def _draw_speech_bubble(frame, dialogue):
    """Vẽ bong bóng thoại tiếng Việt đè lên khung, chọn góc ít chi tiết nhất."""
    draw = ImageDraw.Draw(frame)
    bubble = layout_speech_bubble(draw, dialogue)
    if bubble is None:
        return frame

    width, height = bubble["width"], bubble["height"]
    margin = BUBBLE_MARGIN
    edges = ImageOps.grayscale(frame).filter(ImageFilter.FIND_EDGES)

    candidates = []
    for side in ("left", "right"):
        for vert in ("top", "bottom"):
            x = margin if side == "left" else FRAME_SIZE - margin - width
            y = margin if vert == "top" else FRAME_SIZE - margin - height
            if vert == "top":
                region = (x, y, x + width, y + height + BUBBLE_TAIL_H)
            else:
                region = (x, y - BUBBLE_TAIL_H, x + width, y + height)
            energy = _region_edge_energy(edges, region)
            # Ưu tiên nhẹ góc trên để bong bóng ít che phần thân/nhân vật phía dưới.
            if vert == "top":
                energy *= 0.95
            candidates.append((energy, side, vert, x, y))
    _, side, vert, x, y = min(candidates, key=lambda item: item[0])

    tail_side = "down" if vert == "top" else "up"
    radius = min(BUBBLE_RADIUS, height // 2, width // 2)
    lo = radius + BUBBLE_TAIL_HALF_BASE
    hi = width - lo
    desired = width * (0.3 if side == "left" else 0.7)
    tail_center = width / 2 if lo > hi else max(lo, min(hi, desired))
    tail_dx = 12 if side == "left" else -12

    layer = _render_bubble_layer(width, height, tail_side, tail_center, tail_dx)
    pad = BUBBLE_RENDER_PAD
    layer_x = x - pad
    layer_y = (y - pad) if tail_side == "down" else (y - BUBBLE_TAIL_H - pad)
    frame.paste(layer, (layer_x, layer_y), layer)

    draw = ImageDraw.Draw(frame)
    font = bubble["font"]
    text = "\n".join(bubble["lines"])
    bbox = draw.multiline_textbbox(
        (0, 0), text, font=font, spacing=BUBBLE_LINE_SPACING, align="center"
    )
    text_x = x + (width - (bbox[2] - bbox[0])) / 2 - bbox[0]
    text_y = y + (height - (bbox[3] - bbox[1])) / 2 - bbox[1]
    draw.multiline_text(
        (text_x, text_y),
        text,
        font=font,
        fill=BUBBLE_TEXT,
        spacing=BUBBLE_LINE_SPACING,
        align="center",
    )
    return frame


def make_error_placeholder(index, error_message):
    """Tạo ảnh placeholder xám nhạt báo lỗi nhỏ cho khung không sinh được ảnh."""
    image = Image.new("RGB", (FRAME_SIZE, FRAME_SIZE), "#f1f2f3")
    draw = ImageDraw.Draw(image)
    try:
        title_font = load_font(22)
        detail_font = load_font(PLACEHOLDER_FONT_SIZE)
    except Exception:  # noqa: BLE001 - placeholder không được làm sập cả trang
        title_font = ImageFont.load_default()
        detail_font = ImageFont.load_default()

    title = f"Khung {index + 1}: không tạo được ảnh"
    title_lines = textwrap.wrap(title, width=28) or [title]

    detail = " ".join((error_message or "Lỗi không xác định").split())
    if len(detail) > 150:
        detail = detail[:147] + "..."
    detail_lines = textwrap.wrap(detail, width=42)[:5]

    title_line_height = 28
    detail_line_height = 24
    total_height = (
        len(title_lines) * title_line_height
        + 12
        + len(detail_lines) * detail_line_height
    )
    y = (FRAME_SIZE - total_height) // 2
    for line in title_lines:
        width = draw.textlength(line, font=title_font)
        draw.text(((FRAME_SIZE - width) / 2, y), line, font=title_font, fill="#333333")
        y += title_line_height

    y += 12
    for line in detail_lines:
        width = draw.textlength(line, font=detail_font)
        draw.text(((FRAME_SIZE - width) / 2, y), line, font=detail_font, fill="#666666")
        y += detail_line_height

    draw.rectangle(
        [8, 8, FRAME_SIZE - 9, FRAME_SIZE - 9],
        outline="#c7c7c7",
        width=2,
    )
    return image


def compose_comic_page(images, dialogues):
    """Ghép ảnh thành lưới động 2 cột, vẽ lời thoại trong bong bóng; khung lẻ căn giữa."""
    if not images or len(images) != len(dialogues):
        raise ValueError("Số lượng ảnh và lời thoại phải khớp nhau và không được rỗng.")

    total_panels = len(images)
    cols = GRID_COLS
    rows = math.ceil(total_panels / cols)
    page_width = 2 * OUTER_MARGIN + cols * FRAME_SIZE + (cols - 1) * GRID_GAP
    page_height = 2 * OUTER_MARGIN + rows * FRAME_SIZE + (rows - 1) * GRID_GAP

    # Nền xám nhạt để lộ ô trống gọn gàng khi số khung là số lẻ.
    page = Image.new("RGB", (page_width, page_height), PAGE_BACKGROUND)
    draw = ImageDraw.Draw(page)

    for index, (image, dialogue) in enumerate(zip(images, dialogues)):
        row, col = divmod(index, cols)

        # Khung cuối cùng của hàng lẻ được căn giữa trang.
        if index == total_panels - 1 and total_panels % cols == 1:
            x = (page_width - FRAME_SIZE) // 2
        else:
            x = OUTER_MARGIN + col * (FRAME_SIZE + GRID_GAP)
        y = OUTER_MARGIN + row * (FRAME_SIZE + GRID_GAP)

        # Ảnh khung: đưa về đúng 512x512, vẽ bong bóng thoại đè lên rồi dán vào trang.
        frame = image.convert("RGB")
        if frame.size != (FRAME_SIZE, FRAME_SIZE):
            frame = frame.resize((FRAME_SIZE, FRAME_SIZE), Image.Resampling.LANCZOS)
        _draw_speech_bubble(frame, dialogue)
        page.paste(frame, (x, y))
        draw.rectangle(
            [x, y, x + FRAME_SIZE - 1, y + FRAME_SIZE - 1],
            outline=BORDER_COLOR,
            width=2,
        )

    return page


# ---------------------------------------------------------------------------
# Hàm xử lý chính cho Gradio
# ---------------------------------------------------------------------------
def friendly_error(exc):
    """Chuyển lỗi kỹ thuật thành thông báo tiếng Việt dễ hiểu."""
    message = redact_secrets(exc).strip()
    lowered = message.lower()
    if isinstance(exc, requests.Timeout) or "timeout" in lowered or "timed out" in lowered:
        return "hết thời gian chờ (timeout), vui lòng thử lại sau."
    if "free tier" in lowered and ("billing" in lowered or "not available" in lowered):
        return (
            "Project của GEMINI_API_KEY không được sử dụng Gemini API bậc miễn phí "
            "(Google yêu cầu bật billing). Hãy tạo API key mới từ project cá nhân "
            "trong Google AI Studio hoặc bật thanh toán."
        )
    if any(
        token in lowered
        for token in ("api key", "api_key", "unauthenticated", "permission denied", "401", "403")
    ):
        return "GEMINI_API_KEY không hợp lệ hoặc không có quyền truy cập Gemini API."
    if any(
        token in lowered
        for token in ("429", "quota", "resource_exhausted", "rate limit")
    ):
        return "Gemini API đang hết hạn mức tạm thời (rate limit), vui lòng thử lại sau ít phút."
    return message[:400] if message else exc.__class__.__name__


def create_comic(idea, style, num_panels=DEFAULT_PANELS, progress_cb=None):
    """Handler chính: ý tưởng -> kịch bản num_panels khung -> ảnh song song -> trang truyện."""
    create_started = time.time()

    def report_progress(message):
        if progress_cb is None:
            return
        try:
            progress_cb(message)
        except Exception:  # noqa: BLE001 - callback tiến trình không được làm hỏng tác vụ
            logger.debug("Lỗi callback tiến trình:", exc_info=True)

    idea = (idea or "").strip()
    if not idea:
        raise gr.Error("Vui lòng nhập ý tưởng câu chuyện trước khi tạo truyện tranh.")

    try:
        num_panels = int(round(float(num_panels)))
    except (TypeError, ValueError):
        num_panels = DEFAULT_PANELS
    num_panels = max(MIN_PANELS, min(MAX_PANELS, num_panels))

    api_key = get_api_key()
    style = (style or STYLE_CHOICES[0]).strip()
    logger.info(
        "Bắt đầu tạo truyện: %d khung | phong cách=%s | ý tưởng=%s",
        num_panels,
        style,
        idea[:150],
    )

    script_started = time.time()
    try:
        panels = generate_script(idea, style, api_key, num_panels)
    except gr.Error:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Sinh kịch bản thất bại sau %.1fs: %s: %s",
            time.time() - script_started,
            type(exc).__name__,
            redact_secrets(str(exc))[:1000],
        )
        logger.debug("Chi tiết lỗi sinh kịch bản:\n%s", redact_secrets(traceback.format_exc()))
        raise gr.Error(
            f"Không thể sinh kịch bản bằng Gemini API: {friendly_error(exc)}"
        ) from exc
    logger.info(
        "Đã sinh kịch bản %d khung sau %.1fs.",
        len(panels),
        time.time() - script_started,
    )
    report_progress(
        f"Đã sinh kịch bản {len(panels)} khung. Đang vẽ ảnh (0/{len(panels)})..."
    )

    # Seed ngẫu nhiên mỗi lần tạo để ra bộ ảnh mới; từng khung tăng dần base_seed + i.
    base_seed = random.randint(1, 1_000_000)
    images = [None] * len(panels)
    completed_panels = 0

    # Sinh song song 3 ảnh/lần; khung nào lỗi sau retry thì thay bằng placeholder.
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_index = {
            executor.submit(
                generate_panel_image,
                panel["image_prompt"],
                style,
                base_seed + index,
            ): index
            for index, panel in enumerate(panels)
        }
        for future in as_completed(future_to_index):
            index = future_to_index[future]
            try:
                images[index] = future.result()
                completed_panels += 1
                logger.info(
                    "Khung %d/%d đã có ảnh (%.1fs kể từ lúc bắt đầu).",
                    index + 1,
                    len(panels),
                    time.time() - create_started,
                )
                report_progress(
                    f"Đang vẽ ảnh: {completed_panels}/{len(panels)} khung xong..."
                )
            except Exception as exc:  # noqa: BLE001 - không làm sập cả trang truyện
                error_text = describe_image_error(exc)
                completed_panels += 1
                logger.warning(
                    "Khung %d/%d lỗi, dùng ảnh placeholder: %s",
                    index + 1,
                    len(panels),
                    redact_secrets(error_text),
                )
                images[index] = make_error_placeholder(index, error_text)
                report_progress(
                    f"Đang vẽ ảnh: {completed_panels}/{len(panels)} khung xong "
                    f"(khung {index + 1} lỗi, dùng ảnh thay thế)..."
                )

    report_progress("Đang ghép trang truyện hoàn chỉnh...")
    try:
        page = compose_comic_page(images, [panel["dialogue"] for panel in panels])
    except Exception as exc:  # noqa: BLE001
        logger.exception("Ghép trang truyện thất bại: %s", redact_secrets(exc))
        raise gr.Error(f"Lỗi khi ghép trang truyện: {friendly_error(exc)}") from exc

    logger.info(
        "Hoàn tất trang truyện %dx%d (%d khung) trong %.1fs.",
        page.width,
        page.height,
        len(panels),
        time.time() - create_started,
    )
    return page, panels


# ---------------------------------------------------------------------------
# Tác vụ nền + polling: tránh để trình duyệt giữ kết nối SSE dài 3-8 phút
# (kết nối có thể bị ngắt giữa chừng khiến UI báo "Failed" dù server vẫn chạy).
# ---------------------------------------------------------------------------
_JOBS_LOCK = threading.Lock()
_JOBS = {}
_LATEST_JOB_ID = None
JOB_KEEP_SECONDS = 1800


def _prune_jobs_locked():
    """Xóa bớt job cũ đã kết thúc để không giữ ảnh trong RAM vô hạn."""
    now = time.time()
    stale_ids = [
        job_id
        for job_id, job in _JOBS.items()
        if job.get("status") != "running"
        and now - job.get("started", now) > JOB_KEEP_SECONDS
    ]
    for job_id in stale_ids:
        _JOBS.pop(job_id, None)


def _format_running_status(job):
    elapsed = time.time() - job.get("started", time.time())
    return f"⏳ {job.get('progress') or 'Đang xử lý...'} ({elapsed:.0f}s)"


def _run_comic_job(job_id, idea, style, num_panels):
    """Chạy create_comic trong thread nền và ghi kết quả vào job store."""

    def update_job(**changes):
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job is not None:
                job.update(changes)

    def progress_cb(message):
        update_job(progress=message)

    try:
        page, panels = create_comic(
            idea, style, num_panels, progress_cb=progress_cb
        )
    except gr.Error as exc:
        message = str(getattr(exc, "message", None) or exc).strip()
        logger.warning(
            "Job %s thất bại: %s", job_id[:8], redact_secrets(message)
        )
        update_job(status="error", message=message, finished=time.time())
    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "Job %s lỗi không mong đợi: %s", job_id[:8], redact_secrets(exc)
        )
        update_job(
            status="error",
            message=f"Lỗi không mong đợi: {friendly_error(exc)}",
            finished=time.time(),
        )
    else:
        update_job(status="done", page=page, panels=panels, finished=time.time())


def start_generate(idea, style, num_panels):
    """Bấm nút Tạo truyện: kiểm tra nhanh rồi đẩy việc nặng sang thread nền."""
    global _LATEST_JOB_ID

    idea = (idea or "").strip()
    if not idea:
        return (
            None,
            None,
            "❌ Vui lòng nhập ý tưởng câu chuyện trước khi tạo truyện tranh.",
        )

    try:
        get_api_key()
    except gr.Error as exc:
        message = str(getattr(exc, "message", None) or exc).strip()
        return None, None, f"❌ {message}"

    try:
        num_panels = int(round(float(num_panels)))
    except (TypeError, ValueError):
        num_panels = DEFAULT_PANELS
    num_panels = max(MIN_PANELS, min(MAX_PANELS, num_panels))
    style = (style or STYLE_CHOICES[0]).strip()

    with _JOBS_LOCK:
        _prune_jobs_locked()
        current = _JOBS.get(_LATEST_JOB_ID) if _LATEST_JOB_ID else None
        if current is not None and current.get("status") == "running":
            return (
                gr.skip(),
                gr.skip(),
                "⏳ Một truyện khác đang được tạo, vui lòng chờ hoàn tất. "
                + _format_running_status(current),
            )

        job_id = uuid.uuid4().hex
        _JOBS[job_id] = {
            "status": "running",
            "started": time.time(),
            "finished": None,
            "progress": "Đang sinh kịch bản bằng Gemini...",
            "page": None,
            "panels": None,
            "message": "",
            "delivered": False,
        }
        _LATEST_JOB_ID = job_id

    worker = threading.Thread(
        target=_run_comic_job,
        args=(job_id, idea, style, num_panels),
        name=f"comic-job-{job_id[:8]}",
        daemon=True,
    )
    worker.start()
    logger.info(
        "Đã nhận yêu cầu (job %s): %d khung | phong cách=%s | ý tưởng=%s",
        job_id[:8],
        num_panels,
        style,
        idea[:150],
    )
    return (
        None,
        None,
        f"⏳ Đang sinh kịch bản và vẽ tranh ({num_panels} khung, có thể mất 3-8 phút). "
        "Tiến trình sẽ tự cập nhật; bạn có thể chuyển tab khác trong lúc chờ.",
    )


def poll_job():
    """Được gr.Timer gọi định kỳ (~2s/lần) để lấy trạng thái/kết quả mới nhất.

    Mỗi lần gọi trả về rất nhanh nên trình duyệt không phải giữ kết nối dài;
    kể cả khi tab bị ngủ hay F5, job vẫn chạy trên server và kết quả sẽ hiện lại.
    """
    with _JOBS_LOCK:
        job = _JOBS.get(_LATEST_JOB_ID) if _LATEST_JOB_ID else None
        if job is None or job.get("delivered"):
            return gr.skip(), gr.skip(), gr.skip()

        status = job.get("status")
        if status == "running":
            return gr.skip(), gr.skip(), _format_running_status(job)

        if status == "error":
            job["delivered"] = True
            return (
                None,
                None,
                f"❌ {job.get('message') or 'Không rõ lỗi.'}",
            )

        if status == "done":
            job["delivered"] = True
            started = job.get("started", time.time())
            finished = job.get("finished") or time.time()
            panels = job.get("panels") or []
            return (
                job.get("page"),
                panels,
                f"✅ Đã tạo truyện {len(panels)} khung trong {finished - started:.0f} giây. "
                "Bạn có thể tải ảnh và JSON ở bên dưới.",
            )

        job["delivered"] = True
        return None, None, f"❌ Trạng thái tác vụ không xác định: {status}"


# ---------------------------------------------------------------------------
# Giao diện Gradio: phong cách "xưởng in truyện tranh" (giấy ấm, mực đen, đỏ son)
# - Giao diện cố định ở nền sáng, không phụ thuộc dark mode của trình duyệt.
# - Theme và CSS được truyền vào launch() theo đúng API của Gradio 6.
# ---------------------------------------------------------------------------
APP_HEAD = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Be+Vietnam+Pro:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;500;600&family=Lora:ital,wght@0,500;0,600;0,700;1,500;1,600&display=swap" rel="stylesheet">
"""

APP_THEME = gr.themes.Base(
    primary_hue=gr.themes.colors.red,
    secondary_hue=gr.themes.colors.stone,
    neutral_hue=gr.themes.colors.stone,
    font=["Be Vietnam Pro", "Segoe UI", "system-ui", "sans-serif"],
    font_mono=["IBM Plex Mono", "ui-monospace", "Consolas", "monospace"],
    radius_size=gr.themes.sizes.radius_sm,
    spacing_size=gr.themes.sizes.spacing_md,
).set(
    # Nền giấy ấm cho cả light lẫn dark để giao diện luôn đúng ý đồ thiết kế.
    body_background_fill="#f3ede0",
    body_background_fill_dark="#f3ede0",
    body_text_color="#171512",
    body_text_color_dark="#171512",
    body_text_color_subdued="#6b6255",
    body_text_color_subdued_dark="#6b6255",
    body_text_size="14px",
    body_text_weight="400",
    background_fill_primary="#fffdf8",
    background_fill_primary_dark="#fffdf8",
    background_fill_secondary="#ebe2d0",
    background_fill_secondary_dark="#ebe2d0",
    border_color_primary="#171512",
    border_color_primary_dark="#171512",
    border_color_accent="#d4452a",
    border_color_accent_dark="#d4452a",
    border_color_accent_subdued="#e7b3a5",
    border_color_accent_subdued_dark="#e7b3a5",
    color_accent="#d4452a",
    color_accent_soft="#f6d9cf",
    color_accent_soft_dark="#f6d9cf",
    link_text_color="#b1381f",
    link_text_color_dark="#b1381f",
    link_text_color_hover="#d4452a",
    link_text_color_hover_dark="#d4452a",
    link_text_color_active="#b1381f",
    link_text_color_active_dark="#b1381f",
    link_text_color_visited="#b1381f",
    link_text_color_visited_dark="#b1381f",
    code_background_fill="#f7f1e5",
    code_background_fill_dark="#f7f1e5",
    # Các khối component để trong suốt; khung giấy do card tự vẽ bằng CSS.
    block_background_fill="transparent",
    block_background_fill_dark="transparent",
    block_border_color="#171512",
    block_border_color_dark="#171512",
    block_border_width="0px",
    block_border_width_dark="0px",
    block_padding="0px",
    block_radius="4px",
    block_shadow="none",
    block_shadow_dark="none",
    block_info_text_color="#5c554a",
    block_info_text_color_dark="#5c554a",
    block_info_text_size="11px",
    block_info_text_weight="600",
    block_label_background_fill="transparent",
    block_label_background_fill_dark="transparent",
    block_label_text_color="#5c554a",
    block_label_text_color_dark="#5c554a",
    block_label_text_size="11px",
    block_label_text_weight="600",
    block_label_radius="0px",
    block_label_shadow="none",
    block_title_background_fill="transparent",
    block_title_background_fill_dark="transparent",
    block_title_border_width="0px",
    block_title_border_width_dark="0px",
    block_title_padding="0px",
    block_title_text_color="#171512",
    block_title_text_color_dark="#171512",
    block_title_text_size="13px",
    block_title_text_weight="600",
    panel_background_fill="transparent",
    panel_background_fill_dark="transparent",
    panel_border_color="#171512",
    panel_border_color_dark="#171512",
    panel_border_width="0px",
    panel_border_width_dark="0px",
    # Ô nhập liệu: nền giấy trắng ngà, viền mực, focus đỏ son.
    input_background_fill="#fffefb",
    input_background_fill_dark="#fffefb",
    input_background_fill_focus="#ffffff",
    input_background_fill_focus_dark="#ffffff",
    input_background_fill_hover="#ffffff",
    input_background_fill_hover_dark="#ffffff",
    input_border_color="#171512",
    input_border_color_dark="#171512",
    input_border_color_hover="#171512",
    input_border_color_hover_dark="#171512",
    input_border_color_focus="#d4452a",
    input_border_color_focus_dark="#d4452a",
    input_border_width="1.5px",
    input_border_width_dark="1.5px",
    input_radius="4px",
    input_shadow="none",
    input_shadow_dark="none",
    input_shadow_focus="none",
    input_shadow_focus_dark="none",
    input_padding="12px 13px",
    input_placeholder_color="#9a8f7f",
    input_placeholder_color_dark="#9a8f7f",
    input_text_size="14px",
    input_text_weight="400",
    loader_color="#d4452a",
    loader_color_dark="#d4452a",
    slider_color="#d4452a",
    slider_color_dark="#d4452a",
    # Nút bấm phẳng kiểu in lụa: đỏ son, viền mực, bóng đổ lệch khối.
    button_border_width="1.5px",
    button_border_width_dark="1.5px",
    button_transition="all .12s ease",
    button_transform_hover="translate(-1px, -1px)",
    button_transform_active="translate(2px, 2px)",
    button_large_radius="4px",
    button_large_padding="13px 20px",
    button_large_text_size="15px",
    button_large_text_weight="700",
    button_medium_radius="4px",
    button_small_radius="4px",
    button_primary_background_fill="#d4452a",
    button_primary_background_fill_dark="#d4452a",
    button_primary_background_fill_hover="#bd3a22",
    button_primary_background_fill_hover_dark="#bd3a22",
    button_primary_border_color="#171512",
    button_primary_border_color_dark="#171512",
    button_primary_border_color_hover="#171512",
    button_primary_border_color_hover_dark="#171512",
    button_primary_text_color="#fffdf8",
    button_primary_text_color_dark="#fffdf8",
    button_primary_text_color_hover="#fffdf8",
    button_primary_text_color_hover_dark="#fffdf8",
    button_primary_shadow="5px 5px 0 #171512",
    button_primary_shadow_dark="5px 5px 0 #171512",
    button_primary_shadow_hover="7px 7px 0 #171512",
    button_primary_shadow_hover_dark="7px 7px 0 #171512",
    button_primary_shadow_active="2px 2px 0 #171512",
    button_primary_shadow_active_dark="2px 2px 0 #171512",
    button_secondary_background_fill="#fffdf8",
    button_secondary_background_fill_dark="#fffdf8",
    button_secondary_background_fill_hover="#f6d9cf",
    button_secondary_background_fill_hover_dark="#f6d9cf",
    button_secondary_border_color="#171512",
    button_secondary_border_color_dark="#171512",
    button_secondary_border_color_hover="#171512",
    button_secondary_border_color_hover_dark="#171512",
    button_secondary_text_color="#171512",
    button_secondary_text_color_dark="#171512",
    button_secondary_text_color_hover="#7a2412",
    button_secondary_text_color_hover_dark="#7a2412",
    button_secondary_shadow="none",
    button_secondary_shadow_dark="none",
    button_secondary_shadow_hover="none",
    button_secondary_shadow_hover_dark="none",
    button_secondary_shadow_active="none",
    button_secondary_shadow_active_dark="none",
    error_background_fill="#fbe4dd",
    error_background_fill_dark="#fbe4dd",
    error_border_color="#d4452a",
    error_border_color_dark="#d4452a",
    error_icon_color="#d4452a",
    error_icon_color_dark="#d4452a",
    error_text_color="#7a2412",
    error_text_color_dark="#7a2412",
    accordion_text_color="#171512",
    accordion_text_color_dark="#171512",
    table_border_color="#171512",
    table_border_color_dark="#171512",
    table_even_background_fill="#fffdf8",
    table_even_background_fill_dark="#fffdf8",
    table_odd_background_fill="#f7f1e5",
    table_odd_background_fill_dark="#f7f1e5",
    table_text_color="#171512",
    table_text_color_dark="#171512",
    table_radius="4px",
    shadow_drop="none",
    shadow_drop_lg="none",
    shadow_inset="none",
)

APP_CSS = """
html, body { color-scheme: light !important; }
body {
  margin: 0;
  background-color: #f3ede0 !important;
  background-image: radial-gradient(rgba(23, 21, 18, 0.085) 1px, transparent 1.3px);
  background-size: 16px 16px;
  color: #171512;
  font-family: "Be Vietnam Pro", "Segoe UI", system-ui, sans-serif;
}
::selection { background: #d4452a; color: #fffdf8; }
.gradio-container {
  max-width: 1180px !important;
  width: 100% !important;
  margin: 0 auto !important;
  padding: 22px 26px 26px !important;
  background: transparent !important;
  color: #171512 !important;
  font-family: "Be Vietnam Pro", "Segoe UI", system-ui, sans-serif !important;
}
.gradio-container main, .gradio-container .wrap { background: transparent !important; }
footer[aria-label="Gradio footer navigation"] { display: none !important; }
#page { gap: 0 !important; }

/* ---------- Masthead kiểu tạp chí ---------- */
.masthead { padding: 0; margin: 0; }
.masthead-top {
  display: flex; justify-content: space-between; align-items: center; gap: 14px;
  padding: 9px 2px; border-top: 3px solid #171512; border-bottom: 1px solid #171512;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace;
  font-size: 10.5px; font-weight: 500; letter-spacing: 0.14em; text-transform: uppercase;
  color: #171512;
}
.masthead-top .muted { color: #8a8072; }
.masthead-main {
  display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr);
  gap: 36px; align-items: end; padding: 32px 2px 28px;
}
.masthead h1 {
  margin: 0; color: #171512;
  font-family: "Lora", Georgia, "Times New Roman", serif;
  font-size: clamp(34px, 4.6vw, 56px); line-height: 1.06; font-weight: 600;
  letter-spacing: -0.02em;
}
.masthead h1 em { font-style: italic; font-weight: 500; color: #d4452a; }
.masthead .lede {
  margin: 0 0 5px; max-width: 42ch; color: #4f483e;
  font-size: 14.5px; line-height: 1.72;
}
.masthead-steps { display: flex; border-top: 1px solid #171512; border-bottom: 1px solid #171512; }
.masthead-steps span {
  flex: 1 1 0; padding: 9px 4px 9px 2px;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace;
  font-size: 10.5px; font-weight: 500; letter-spacing: 0.12em; text-transform: uppercase;
  color: #5c554a; border-right: 1px solid rgba(23, 21, 18, 0.22);
}
.masthead-steps span:last-child { border-right: none; }
.masthead-steps b { color: #d4452a; font-weight: 600; margin-right: 6px; }

/* ---------- Hai cột chính ---------- */
#studio {
  gap: 28px !important; align-items: flex-start !important;
  margin-top: 26px !important;
}
#idea-card, #result-card {
  background: #fffdf8 !important;
  border: 1.5px solid #171512 !important;
  border-radius: 4px !important;
  box-shadow: 7px 7px 0 #171512 !important;
  padding: 24px 24px 22px !important;
  gap: 15px !important;
  min-width: min(320px, 100%) !important;
}
#idea-card .form, #result-card .form {
  background: transparent !important; border: none !important;
  box-shadow: none !important; padding: 0 !important; gap: 15px !important;
}
.sec-head { display: flex; align-items: flex-start; gap: 12px; }
.sec-no {
  flex: none; margin-top: 3px; display: inline-flex; align-items: center; justify-content: center;
  min-width: 30px; padding: 4px 7px 3px; border-radius: 2px;
  background: #171512; color: #fffdf8;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace;
  font-size: 10.5px; font-weight: 500; letter-spacing: 0.08em; line-height: 1.2;
}
.sec-head h2 {
  margin: 0 0 3px; color: #171512;
  font-family: "Lora", Georgia, "Times New Roman", serif;
  font-size: 24px; line-height: 1.22; font-weight: 600; letter-spacing: -0.015em;
}
.sec-head p { margin: 0; color: #6b6255; font-size: 12.5px; line-height: 1.55; }

/* Nhãn các trường: chữ mono in hoa nhỏ */
#page [data-testid="block-info"] {
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 10.5px !important; font-weight: 600 !important;
  letter-spacing: 0.12em !important; text-transform: uppercase !important;
  color: #5c554a !important; line-height: 1.3 !important;
}

/* Ô ý tưởng */
#idea-card #idea-input, #idea-card #idea-input label {
  background: transparent !important; box-shadow: none !important; border: none !important;
}
#idea-card #idea-input label.show_textbox_border {
  display: flex !important; flex-direction: column !important; align-items: stretch !important;
  gap: 5px !important; padding: 11px 13px 10px !important;
  background: #fffefb !important; border: 1.5px solid #171512 !important;
  border-radius: 4px !important; box-shadow: 3px 3px 0 rgba(23, 21, 18, 0.14) !important;
  transition: border-color .15s ease, box-shadow .15s ease, background .15s ease;
}
#idea-card #idea-input label.show_textbox_border:focus-within {
  border-color: #d4452a !important; background: #ffffff !important;
  box-shadow: 3px 3px 0 rgba(212, 69, 42, 0.25) !important;
}
#idea-card #idea-input textarea {
  width: 100% !important; min-height: 108px !important; resize: vertical !important;
  margin: 0 !important; padding: 0 !important; border: none !important; outline: none !important;
  background: transparent !important; box-shadow: none !important;
  color: #171512 !important; font-family: "Be Vietnam Pro", "Segoe UI", sans-serif !important;
  font-size: 14.5px !important; line-height: 1.65 !important;
  -webkit-text-fill-color: #171512 !important; opacity: 1 !important;
}
#idea-card #idea-input textarea::placeholder { color: #9a8f7f !important; -webkit-text-fill-color: #9a8f7f !important; }

/* Dropdown phong cách vẽ */
#idea-card .wrap-inner {
  display: flex !important; align-items: center !important; min-height: 43px !important;
  padding: 0 10px 0 12px !important; background: #fffefb !important;
  border: 1.5px solid #171512 !important; border-radius: 4px !important;
  box-shadow: 3px 3px 0 rgba(23, 21, 18, 0.14) !important;
  transition: border-color .15s ease, box-shadow .15s ease, background .15s ease;
}
#idea-card .wrap-inner:focus-within {
  border-color: #d4452a !important; background: #ffffff !important;
  box-shadow: 3px 3px 0 rgba(212, 69, 42, 0.25) !important;
}
#idea-card .wrap-inner input[role="combobox"] {
  width: 100% !important; margin: 0 !important; padding: 9px 0 !important;
  border: none !important; outline: none !important; background: transparent !important;
  box-shadow: none !important; color: #171512 !important;
  font-family: "Be Vietnam Pro", "Segoe UI", sans-serif !important;
  font-size: 14px !important; font-weight: 500 !important;
  -webkit-text-fill-color: #171512 !important;
}
#idea-card .wrap-inner .dropdown-arrow { fill: #171512 !important; }

/* Slider số khung */
#idea-card .slider_input_container { padding: 2px 0 3px !important; gap: 10px !important; }
#idea-card .tab-like-container {
  display: flex !important; align-items: center !important; gap: 1px !important;
  padding: 2px 4px !important; background: #fffefb !important;
  border: 1.5px solid #171512 !important; border-radius: 4px !important;
  box-shadow: 2px 2px 0 rgba(23, 21, 18, 0.14) !important;
}
#idea-card input[data-testid="number-input"] {
  width: 30px !important; margin: 0 !important; padding: 2px 0 !important;
  border: none !important; outline: none !important; background: transparent !important;
  color: #171512 !important; text-align: center;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 13px !important; font-weight: 600 !important;
}
#idea-card .reset-button {
  margin: 0 !important; padding: 2px 4px !important; border: none !important;
  background: transparent !important; color: #6b6255 !important;
  font-size: 12px !important; line-height: 1 !important; cursor: pointer;
}
#idea-card .reset-button:hover { color: #d4452a !important; }
#idea-card input[data-testid="range-input"] {
  -webkit-appearance: none !important; appearance: none !important;
  height: 20px !important; margin: 0 !important; padding: 0 !important;
  background: transparent !important; accent-color: #d4452a !important; cursor: pointer;
}
#idea-card input[data-testid="range-input"]::-webkit-slider-runnable-track {
  height: 6px !important; border-radius: 999px !important;
  background: linear-gradient(to right, #d4452a 0 var(--range_progress), rgba(23, 21, 18, 0.16) var(--range_progress)) !important;
}
#idea-card input[data-testid="range-input"]::-webkit-slider-thumb {
  -webkit-appearance: none !important; appearance: none !important;
  width: 18px !important; height: 18px !important; margin-top: -6px !important;
  background: #d4452a !important; border: 2px solid #171512 !important;
  border-radius: 50% !important; box-shadow: 2px 2px 0 rgba(23, 21, 18, 0.28) !important;
}
#idea-card input[data-testid="range-input"]::-moz-range-track {
  height: 6px !important; border-radius: 999px !important; background: rgba(23, 21, 18, 0.16) !important;
}
#idea-card input[data-testid="range-input"]::-moz-range-progress {
  height: 6px !important; border-radius: 999px !important; background: #d4452a !important;
}
#idea-card input[data-testid="range-input"]::-moz-range-thumb {
  width: 15px !important; height: 15px !important;
  background: #d4452a !important; border: 2px solid #171512 !important;
  border-radius: 50% !important; box-shadow: 2px 2px 0 rgba(23, 21, 18, 0.28) !important;
}
#idea-card .min_value, #idea-card .max_value {
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 11px !important; color: #8a8072 !important;
}

/* Nút tạo truyện */
#generate-btn {
  width: 100% !important; min-height: 48px !important; margin-top: 2px !important;
  background: #d4452a !important; color: #fffdf8 !important;
  border: 1.5px solid #171512 !important; border-radius: 4px !important;
  box-shadow: 5px 5px 0 #171512 !important;
  font-family: "Be Vietnam Pro", "Segoe UI", sans-serif !important;
  font-size: 15px !important; font-weight: 700 !important; letter-spacing: 0.01em !important;
  transition: transform .12s ease, box-shadow .12s ease, background .12s ease !important;
}
#generate-btn::after { content: "→"; display: inline-block; margin-left: 9px; font-weight: 600; transition: transform .12s ease; }
#generate-btn:hover::after { transform: translateX(3px); }
#generate-btn:hover {
  background: #bd3a22 !important; transform: translate(-1px, -1px) !important;
  box-shadow: 7px 7px 0 #171512 !important;
}
#generate-btn:active {
  transform: translate(3px, 3px) !important; box-shadow: 2px 2px 0 #171512 !important;
}
#generate-btn:focus-visible { outline: 2px solid #171512 !important; outline-offset: 3px !important; }

.hint { margin: 0; color: #7a7062; font-size: 11.5px; line-height: 1.65; }
.hint b { color: #171512; font-weight: 600; }

/* Ví dụ gợi ý: danh sách kiểu mục lục, không phải chip bo tròn */
#idea-card div.label {
  display: flex; align-items: center; gap: 6px; margin: 4px 0 2px !important;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 10.5px !important; font-weight: 600 !important;
  letter-spacing: 0.13em !important; text-transform: uppercase; color: #8a8072 !important;
}
#idea-card div.label svg { display: none !important; }
#idea-card .gallery {
  display: flex !important; flex-direction: column !important; align-items: flex-start !important;
  gap: 0 !important; padding: 0 !important; margin: 0 !important; overflow: visible !important;
}
#idea-card button.gallery-item {
  display: block !important; width: 100% !important; min-height: 0 !important;
  margin: 0 !important; padding: 5px 0 !important; text-align: left !important;
  background: transparent !important; border: none !important; border-radius: 0 !important;
  box-shadow: none !important; cursor: pointer;
}
#idea-card button.gallery-item:hover { background: transparent !important; }
#idea-card button.gallery-item > span { display: block !important; width: 100% !important; padding: 0 !important; }
#idea-card button.gallery-item .gallery {
  --local-text-width: 100% !important; display: block !important;
  max-width: 100% !important; padding: 0 !important; overflow: visible !important;
  white-space: normal !important; text-overflow: clip !important; -webkit-line-clamp: unset !important;
  font-family: "Be Vietnam Pro", "Segoe UI", sans-serif !important;
  font-size: 12.5px !important; line-height: 1.5 !important; color: #5c554a !important;
  transition: color .12s ease;
}
#idea-card button.gallery-item .gallery::before {
  content: "→ "; font-family: "IBM Plex Mono", monospace; font-weight: 600; color: #d4452a;
}
#idea-card button.gallery-item:hover .gallery { color: #b1381f !important; }

/* Thanh trạng thái: dải mực đen, chữ mono sáng */
#result-card #status-box {
  background: #171512 !important; border: none !important; border-radius: 4px !important;
  box-shadow: 4px 4px 0 #d4452a !important; padding: 12px 15px 11px !important;
  overflow: visible !important;
}
#result-card #status-box label {
  display: flex !important; flex-direction: column !important; gap: 3px !important;
  padding: 0 !important; background: transparent !important; border: none !important;
  box-shadow: none !important; opacity: 1 !important;
}
#result-card #status-box [data-testid="block-info"] {
  margin: 0 !important; color: #c7b9a2 !important; font-size: 10px !important;
  letter-spacing: 0.14em !important;
}
#result-card #status-box textarea {
  height: auto !important; min-height: 36px !important; margin: 0 !important; padding: 0 !important;
  border: none !important; outline: none !important; background: transparent !important;
  box-shadow: none !important; resize: none !important; overflow: hidden !important;
  color: #f6f0e4 !important; -webkit-text-fill-color: #f6f0e4 !important; opacity: 1 !important;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 12px !important; line-height: 1.55 !important; cursor: default !important;
}

/* Khung ảnh thành quả: bản in đóng khung giấy trắng */
#result-card #comic-output {
  background: #fffefb !important; border: 1.5px solid #171512 !important;
  border-radius: 4px !important; padding: 12px !important;
  box-shadow: 4px 4px 0 rgba(23, 21, 18, 0.16) !important; overflow: hidden !important;
}
#comic-output label[data-testid="block-label"] {
  display: flex !important; align-items: center !important; gap: 6px !important;
  position: static !important; float: none !important; width: auto !important;
  margin: 0 0 10px 0 !important; padding: 0 !important;
  background: transparent !important; border: none !important; box-shadow: none !important;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 10.5px !important; font-weight: 600 !important;
  letter-spacing: 0.12em !important; text-transform: uppercase !important;
  color: #5c554a !important; line-height: 1.3 !important;
}
#comic-output label[data-testid="block-label"] > span { display: none !important; }
#comic-output .empty {
  display: flex !important; flex-direction: column !important;
  align-items: center !important; justify-content: center !important; gap: 12px !important;
  min-height: 440px !important; border-radius: 2px !important;
  background-color: #f7f1e5 !important;
  background-image: radial-gradient(rgba(23, 21, 18, 0.13) 1px, transparent 1.2px) !important;
  background-size: 12px 12px !important;
  color: #a79b89 !important;
}
#comic-output .empty .icon { width: 42px !important; height: 42px !important; opacity: 0.45 !important; }
#comic-output .empty::after {
  content: "Trang truyện sẽ xuất hiện ở đây";
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace;
  font-size: 10.5px; font-weight: 500; letter-spacing: 0.12em; text-transform: uppercase;
  color: #8a8072;
}
#comic-output img {
  display: block !important; margin: 0 auto !important; border-radius: 1px !important;
  max-height: 72vh !important; max-width: 100% !important; width: auto !important;
  object-fit: contain !important;
}
#comic-output .image-container { border-radius: 2px !important; overflow: hidden !important; }
#comic-output .icon-button-wrapper {
  top: 8px !important; right: 8px !important; display: flex !important; align-items: center !important;
  gap: 2px !important; padding: 3px !important; background: #fffdf8 !important;
  border: 1px solid #171512 !important; border-radius: 3px !important;
  box-shadow: 2px 2px 0 #171512 !important; opacity: 1 !important;
}
#comic-output .icon-button-wrapper .icon-button {
  display: flex !important; align-items: center !important; justify-content: center !important;
  width: 28px !important; height: 28px !important; padding: 5px !important;
  color: #171512 !important; background: transparent !important;
  border: none !important; border-radius: 2px !important;
}
#comic-output .icon-button-wrapper .icon-button:hover { background: #f6d9cf !important; }
#comic-output .icon-button-wrapper .icon-button > div { width: 16px !important; height: 16px !important; }

/* Kịch bản JSON: mục phụ dạng accordion, đóng sẵn để trang truyện là trung tâm */
#script-accordion {
  background: transparent !important; border: none !important;
  border-top: 1px dashed rgba(23, 21, 18, 0.35) !important; border-radius: 0 !important;
  box-shadow: none !important; margin-top: 2px !important; padding: 0 !important;
  gap: 0 !important;
}
#script-accordion .label-wrap {
  display: flex !important; align-items: center !important; justify-content: space-between !important;
  gap: 10px !important; margin: 0 !important; padding: 12px 0 2px !important;
  background: transparent !important; border: none !important; box-shadow: none !important;
  color: #5c554a !important; cursor: pointer;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 10.5px !important; font-weight: 600 !important;
  letter-spacing: 0.12em !important; text-transform: uppercase !important; line-height: 1.3 !important;
}
#script-accordion .label-wrap > span {
  font-family: inherit !important; font-size: inherit !important; font-weight: inherit !important;
  letter-spacing: inherit !important; line-height: inherit !important; text-transform: inherit !important;
}
#script-accordion .label-wrap:hover { color: #b1381f !important; }
#script-accordion .label-wrap .icon { display: none !important; }
#script-accordion .label-wrap::after {
  content: "+"; flex: none; display: inline-flex; align-items: center; justify-content: center;
  width: 20px; height: 20px; border: 1.5px solid #171512; border-radius: 2px;
  background: transparent; color: #171512;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace;
  font-size: 14px; font-weight: 500; line-height: 1;
  transition: background .12s ease, color .12s ease;
}
#script-accordion .label-wrap:hover::after { background: #f6d9cf; }
#script-accordion .label-wrap.open::after { content: "−"; background: #171512; color: #fffdf8; }
#script-accordion [data-testid="accordion-content"] {
  padding: 8px 0 0 !important; border: none !important; background: transparent !important;
}
#result-card #script-output {
  background: transparent !important; border: none !important;
  box-shadow: none !important; margin: 0 !important; padding: 0 !important;
  max-height: none !important; overflow: visible !important;
}
#script-output .empty-wrapper, #script-output .empty { min-height: 0 !important; padding: 0 !important; }
#script-output .empty .icon { display: none !important; }
#script-output .icon-button-wrapper { top: 8px !important; right: 8px !important; }
#script-output .icon-button {
  width: 28px !important; height: 28px !important; padding: 6px !important;
  color: #5c554a !important; background: #fffdf8 !important;
  border: 1px solid rgba(23, 21, 18, 0.3) !important; border-radius: 3px !important;
}
#script-output .icon-button:hover { background: #f6d9cf !important; color: #171512 !important; }
#script-output .json-holder {
  max-height: 320px !important; overflow: auto !important; margin: 0 !important;
  padding: 10px 12px !important; background: #f7f1e5 !important;
  border: 1px solid rgba(23, 21, 18, 0.25) !important; border-radius: 3px !important;
}
#script-output .json-holder .json-node {
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace !important;
  font-size: 11.5px !important; line-height: 1.6 !important;
}
#script-output .json-holder .line-number { color: #a79b89 !important; }

/* Chân trang */
.colophon {
  display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
  gap: 8px 20px; margin-top: 38px; padding: 12px 2px 2px;
  border-top: 1px solid #171512;
  font-family: "IBM Plex Mono", ui-monospace, Consolas, monospace;
  font-size: 10px; font-weight: 500; letter-spacing: 0.09em; text-transform: uppercase;
  color: #6b6255;
}
.colophon b { color: #171512; font-weight: 600; }
.colophon a { color: #b1381f !important; text-decoration: none; border-bottom: 1px dotted #b1381f; white-space: nowrap; }
.colophon a:hover { color: #d4452a !important; border-bottom-style: solid; }

@media (max-width: 880px) {
  .masthead-main { grid-template-columns: 1fr; gap: 16px; align-items: start; padding: 24px 2px 20px; }
  .masthead-steps { flex-wrap: wrap; }
  .masthead-steps span { flex: 1 1 50%; border-bottom: 1px solid rgba(23, 21, 18, 0.22); }
  .masthead-steps span:nth-child(2) { border-right: none; }
  .masthead-steps span:nth-child(3), .masthead-steps span:nth-child(4) { border-bottom: none; }
  #studio { flex-direction: column !important; align-items: stretch !important; }
  #idea-card, #result-card { width: 100% !important; flex: none !important; }
  /* Gradio thêm padding 32px mỗi bên cho .main trên màn hẹp; nới #page ra cho cân đối. */
  #page {
    width: calc(100% + 64px) !important; max-width: none !important;
    margin-left: -32px !important; margin-right: 0 !important;
  }
}
@media (max-width: 640px) {
  .masthead-top { font-size: 9px; letter-spacing: 0.1em; }
  .masthead-top .muted { display: none; }
  #page {
    width: calc(100% + 84px) !important; max-width: none !important;
    margin-left: -42px !important; margin-right: 0 !important;
  }
  #studio { gap: 24px !important; margin-top: 20px !important; }
  #idea-card, #result-card { padding: 18px 16px 18px !important; box-shadow: 5px 5px 0 #171512 !important; }
  .sec-head h2 { font-size: 21px; }
  #script-accordion .label-wrap { font-size: 9.5px !important; letter-spacing: 0.07em !important; }
  .colophon { gap: 6px !important; }
  #comic-output .empty { min-height: 300px !important; }
}
"""


def build_ui():
    # Gradio cắt ngắn chuỗi ví dụ quá ~60 ký tự khi hiển thị, nên giữ ví dụ gọn.
    examples = [
        ["Chú mèo mướp lạc trong rừng, đom đóm dẫn về nhà."],
        ["Cô bé mất bánh sinh nhật, cả lớp cùng tìm giúp."],
        ["Chú robot nhỏ học trồng cây trên hành tinh khô cằn."],
    ]

    with gr.Blocks(title="Xưởng truyện tranh — Tạo truyện tranh bằng AI") as demo:
        with gr.Column(elem_id="page"):
            gr.HTML(
                """
                <header class="masthead">
                  <div class="masthead-top">
                    <span>Xưởng truyện tranh · Bản demo</span>
                    <span class="muted">Gemini × Pollinations · 4–10 khung</span>
                  </div>
                  <div class="masthead-main">
                    <h1>Một câu ý tưởng,<br><em>một trang truyện.</em></h1>
                    <p class="lede">Nhập ý tưởng bằng tiếng Việt. Hệ thống viết kịch bản, vẽ từng khung theo cùng một phong cách rồi ghép thành trang truyện hai cột để bạn tải về.</p>
                  </div>
                  <div class="masthead-steps">
                    <span><b>01</b>Ý tưởng</span>
                    <span><b>02</b>Kịch bản</span>
                    <span><b>03</b>Vẽ khung</span>
                    <span><b>04</b>Ghép trang</span>
                  </div>
                </header>
                """
            )

            with gr.Row(elem_id="studio"):
                with gr.Column(scale=5, elem_id="idea-card"):
                    gr.HTML(
                        """
                        <div class="sec-head">
                          <span class="sec-no">01</span>
                          <div>
                            <h2>Đặt đề bài</h2>
                            <p>Một đoạn ngắn bằng tiếng Việt là đủ. Càng cụ thể, truyện càng rõ.</p>
                          </div>
                        </div>
                        """
                    )
                    idea_input = gr.Textbox(
                        label="Ý tưởng câu chuyện",
                        placeholder=(
                            "Ví dụ: Chú mèo mướp lạc đường trong khu rừng và được đàn đom đóm "
                            "dẫn về nhà."
                        ),
                        lines=5,
                        elem_id="idea-input",
                    )
                    style_input = gr.Dropdown(
                        choices=STYLE_CHOICES,
                        value=STYLE_CHOICES[0],
                        label="Phong cách vẽ",
                    )
                    panel_count_input = gr.Slider(
                        minimum=MIN_PANELS,
                        maximum=MAX_PANELS,
                        step=1,
                        value=DEFAULT_PANELS,
                        label="Số khung tranh",
                    )
                    generate_button = gr.Button(
                        "Tạo truyện tranh",
                        variant="primary",
                        elem_id="generate-btn",
                    )
                    gr.HTML(
                        '<p class="hint">4 khung mất khoảng <b>3–6 phút</b>, 10 khung khoảng '
                        '<b>8–10 phút</b> — Pollinations miễn phí giới hạn 1 ảnh mỗi 45 giây. '
                        'Bạn có thể chuyển tab khác trong lúc chờ.</p>'
                    )
                    gr.Examples(
                        examples=examples,
                        inputs=[idea_input],
                        label="Ví dụ gợi ý",
                    )

                with gr.Column(scale=7, elem_id="result-card"):
                    gr.HTML(
                        """
                        <div class="sec-head">
                          <span class="sec-no">02</span>
                          <div>
                            <h2>Trang truyện</h2>
                            <p>Ảnh hoàn chỉnh và kịch bản JSON sẽ xuất hiện ở đây.</p>
                          </div>
                        </div>
                        """
                    )
                    status_output = gr.Textbox(
                        label="Trạng thái",
                        value="Sẵn sàng. Nhập ý tưởng rồi bấm Tạo truyện tranh.",
                        interactive=False,
                        lines=2,
                        elem_id="status-box",
                    )
                    # Nút tải ảnh về (download) + xem toàn màn hình.
                    comic_output = gr.Image(
                        label="Trang truyện hoàn chỉnh (lưới 2 cột)",
                        type="pil",
                        interactive=False,
                        buttons=["download", "fullscreen"],
                        elem_id="comic-output",
                    )
                    with gr.Accordion(
                        "Kịch bản JSON do AI sinh ra",
                        open=False,
                        elem_id="script-accordion",
                    ):
                        script_output = gr.JSON(
                            show_label=False,
                            container=False,
                            max_height=360,
                            buttons=["copy"],
                            elem_id="script-output",
                        )
                    # Timer chạy ngầm trong trình duyệt, mỗi 2s hỏi trạng thái job
                    # (request ngắn) thay vì giữ 1 kết nối SSE suốt 3-8 phút.
                    job_timer = gr.Timer(value=2.0, active=True)

            gr.HTML(
                """
                <footer class="colophon">
                  <span><b>Xưởng truyện tranh</b> · Kịch bản: Gemini · Hình ảnh: Pollinations.ai</span>
                  <span>Ảnh có thể mất 45 giây mỗi khung · <a href="/gradio_api/runs" target="_blank" rel="noopener">Lịch sử chạy ↗</a></span>
                </footer>
                """
            )

        generate_button.click(
            fn=start_generate,
            inputs=[idea_input, style_input, panel_count_input],
            outputs=[comic_output, script_output, status_output],
            api_name="create_comic",
        )
        job_timer.tick(
            fn=poll_job,
            inputs=None,
            outputs=[comic_output, script_output, status_output],
            api_name="poll_job",
            show_progress="hidden",
        )

    return demo


if __name__ == "__main__":
    app = build_ui()
    app.queue()
    app.launch(
        server_name="0.0.0.0",
        server_port=8000,
        # Không đẩy traceback nội bộ ra trình duyệt; lỗi đã được báo thân thiện
        # trong ô Trạng thái và ghi chi tiết (đã che API key) vào log container.
        show_error=False,
        theme=APP_THEME,
        css=APP_CSS,
        head=APP_HEAD,
        footer_links=[],
    )
