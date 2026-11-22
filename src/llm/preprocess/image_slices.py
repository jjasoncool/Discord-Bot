"""把圖切成幾塊給讀字的模型：長圖只在整列沒有字的地方下刀；一個畫面大小的圖放大再讀，太大就分格，刀口挪到字最少的位置。

架構定位：LLM 技術層（`llm.preprocess`），只依賴 Pillow、numpy 與同層的 `vision_image`（鋪白底）；不叫模型、不碰網路、
  不認得是哪一顆模型。上層：讀圖（`llm.retrievers.images`）。下層：無。

介面：
- `decode(data, max_pixels=)` → `Decoded`：下載到的圖 → RGB 的 Pillow 圖（透明底鋪白）；解不出來時 `problem` 說為什麼
  （`animated` 動圖、`too_big` 像素太多、`not_image` 認不出是圖或不是 `DOWNLOAD_FORMATS` 的格式、`broken` 圖檔壞了）。
- `plan_slices(image, rules)`：這張圖要分成哪幾塊 → `SlicePlan`（每塊在原圖上的範圍、要放大或縮小幾倍、刀口乾不乾淨）。
- `plan_halves(image, rules, scale=)`：只有一塊的圖結果字太多、模型寫不完時，改分成上下兩塊（倍率照原本那一塊）。
- `render(image, piece)`：照計畫切出一塊、縮放，轉成 JPEG。
- `SliceRules`：大小上限、放大倍率與空白的判定門檻，呼叫端從設定帶進來。

規則：
- 解碼與算像素是 CPU 工作：async 呼叫端自己丟到執行緒。
- 下載到的位元組一律經過 `decode`：先只讀檔頭看像素數，超過 `max_pixels` 不解。幾 MB 的壓縮檔可以宣告幾億像素，
  解開就是好幾 GB，bot 的音樂、插話都在同一個行程裡。解壞了（任何例外）只回 `broken`，不往外丟：一張壞圖不能讓
  整篇文章的圖都沒有。
- 刀口不乾淨（`Slice` 的 `clean_*` 是 False）代表找不到沒有字的位置、硬切的：那一邊多帶 `overlap_rows` 像素，
  被切到的那行字在其中一塊是完整的，呼叫端要自己去掉重複。
- 一塊送進模型的大小用 `Slice.scaled_pixels(圖寬)` 算（分格的塊不是整個圖寬）。

例外與決策：
- 判空白看「這條線上最密的一小段有幾道筆畫邊緣」，不看整條的總數：一列上只有兩個字的小標籤，總數很低卻不是空白；
  最密的那一段躲不掉。長圖的空白要連續好幾列才算，刀下在帶子正中間。門檻的來源與驗證樣本記在交接檔的讀圖區塊。
- 一個畫面大小的圖（不超過 `whole_max_pixels`）放大 `screen_scale` 倍再讀：讀字模型一個影像 token 涵蓋固定的像素，
  字高十來個像素的攻略圖一個 token 裡塞好幾個字，原尺寸讀會把名稱讀成亂字、整塊漏讀；放大兩倍後大多讀得到。
  也不縮小：同一張技能說明圖縮到 88% 後，「擊」全部被讀成別的字。不靠字高判斷要不要放大：量過分不出來
  （小字的攻略圖和讀得好的公告圖字高差不多，插畫的紋理反而像小字），所以一律放大，代價是讀的時間變長。
- 放大後一塊超過 `tile_pixels` 就分格。照色塊或直橫切找面板的做法驗過不行（同一個模板的 14 張一圖流攻略，
  框邊每張切過十幾處標題與內文、面板外的字沒有框到）；分格時每一刀可以從等分的位置挪動一段，挑整條線切過的筆畫
  最少的位置、下在那一段空隙的正中間，同一批圖 70 條刀線沒有一條切過字。直刀切整個圖高，橫刀在每一欄裡各自找
  （各欄字的行位不同）。筆畫算兩種：碰到刀口的、以及順著刀走的（直刀從一道橫筆中間穿過時，左右相鄰的像素一樣，
  只有筆畫上下緣會留下邊緣）。
  不用長圖那種「最密的一小段」挑刀口：立繪的紋理一小段裡也很密，會把刀推進旁邊的字裡（同一批圖有兩張這樣切壞）。
  分格的刀幾乎都會擦過圖畫，一律多帶 `overlap_rows` 像素（只有整條一個筆畫都沒切到才不帶）。
- 只有橫的、解析度特別高的畫面才整張縮到上限：這種圖的字本來就大。
- 長圖的判定擋不住對比很低的字（淺灰字壓在淺色底上）與極小的字：會被當成空白。
- 塊數有上限：超過的部分不讀（`SlicePlan.truncated`），不讓一張極長的圖佔用顯示卡太久。
- 找空白帶時一次只算幾百列：整張圖一次算，一張幾千萬像素的長圖會多吃幾百 MB 記憶體，而 bot 的音樂、插話都在同一個行程。
  分格只用在一個畫面大小以內的圖，整張一起算。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from io import BytesIO
from typing import Optional

import numpy as np
from PIL import Image, UnidentifiedImageError

from llm.preprocess.vision_image import DOWNLOAD_FORMATS, flatten

#: 找空白帶時一次算幾列
_BAND_CHUNK_ROWS = 512
#: 分格時一格最多比等分的大小大幾成（刀口挪動的上限）
_TILE_GROWTH = 1.25


@dataclass(frozen=True)
class SliceRules:
    #: 不超過這個像素數的圖算一個畫面大小：不縮小，照 `screen_scale` 放大；分格時一塊（含挪動）也不超過它太多
    whole_max_pixels: int = 2_400_000
    #: 高不超過寬的這個倍數，算「橫的一個畫面」：超過上面的像素數時整張縮小，不切
    one_screen_ratio: float = 0.75
    #: 要切的長圖，每塊大約多大（高度＝這個值除以圖寬）
    slice_target_pixels: int = 1_500_000
    #: 一張圖最多幾塊，超過的不讀
    max_pieces: int = 12
    #: 硬切時相鄰兩塊各多帶幾像素
    overlap_rows: int = 48
    #: 相鄰兩個像素的亮度差超過這個值，算一道筆畫邊緣
    edge_jump: int = 60
    #: 「最密的一小段」的長度（像素）
    window: int = 96
    #: 一條線上最密的那一段，邊緣數不超過這個值才算沒有字
    blank_max_edges: int = 6
    #: 連續幾列都沒有字才算一條空白帶
    blank_min_rows: int = 10
    #: 一個畫面大小的圖放大幾倍再讀（1＝原尺寸整張給）
    screen_scale: float = 2.0
    #: 放大後一格大約多大（像素）；放大後超過就分格
    tile_pixels: int = 1_500_000
    #: 分格的刀口最多從等分的位置挪動一格寬（高）的幾分之幾
    tile_reach: float = 0.25


@dataclass(frozen=True)
class Slice:
    top: int
    bottom: int
    #: 送進模型前要等比縮放幾倍（小於 1 縮小、大於 1 放大）
    scale: float = 1.0
    #: 四邊是不是落在沒有字的地方（圖的邊緣也算乾淨）
    clean_top: bool = True
    clean_bottom: bool = True
    #: 左右範圍，分格時才有；`right` 是 None 代表到圖的右緣
    left: int = 0
    right: Optional[int] = None
    clean_left: bool = True
    clean_right: bool = True

    def box(self, image_width: int) -> tuple[int, int, int, int]:
        """這一塊在原圖上的範圍（左, 上, 右, 下）。"""
        return self.left, self.top, (image_width if self.right is None else self.right), self.bottom

    def scaled_pixels(self, image_width: int) -> float:
        """縮放後送進模型的像素數。"""
        left, top, right, bottom = self.box(image_width)
        return (right - left) * (bottom - top) * self.scale * self.scale


@dataclass(frozen=True)
class SlicePlan:
    pieces: tuple[Slice, ...]
    #: 塊數超過上限，後面的沒有排進來
    truncated: bool = False

    @property
    def hard_cuts(self) -> int:
        """找不到沒有字的位置、硬切的刀口數（分格時每一塊的右緣與下緣各算一次）。"""
        return sum((not piece.clean_bottom) + (not piece.clean_right) for piece in self.pieces)


@dataclass(frozen=True)
class Decoded:
    """解圖的結果：`image` 有值就是一張能讀的 RGB 圖；沒有時 `problem` 是 `animated`（動圖）、`too_big`（像素太多）、
    `not_image`（認不出是圖：網頁、壞資料、不收的格式）或 `broken`（認得出格式、解到一半壞掉：多半是沒下載完整，
    也可能是檔案用了解析器不支援的寫法）。"""
    image: Optional[Image.Image]
    problem: str = ""


def decode(data: bytes, *, max_pixels: int) -> Decoded:
    """下載到的圖 → RGB；有透明度的鋪白底（透明直接轉 RGB 會變成黑底，淺色字就看不見了）。
    只用 `DOWNLOAD_FORMATS` 的解析器開，其他格式算認不出是圖；先只讀檔頭：像素超過 `max_pixels` 就不解，解完照實際
    尺寸再比一次；Pillow 自己判定的超大圖（`DecompressionBombError`）也一樣。"""
    try:
        image = Image.open(BytesIO(data), formats=DOWNLOAD_FORMATS)
        if image.width * image.height > max_pixels:
            return Decoded(None, "too_big")
        if getattr(image, "is_animated", False):
            return Decoded(None, "animated")
        image.load()
        if image.width * image.height > max_pixels:
            return Decoded(None, "too_big")
        return Decoded(flatten(image))
    except Image.DecompressionBombError:
        return Decoded(None, "too_big")
    except UnidentifiedImageError:
        return Decoded(None, "not_image")
    except Exception:  # 邊界：下載來的位元組是任何人都能指定的輸入，各格式解壞時丟的例外種類不一（NotImplementedError、struct.error、轉色時的 ValueError…），一律當成圖檔壞了
        return Decoded(None, "broken")


# ---------- 長圖：切在整列空白的地方 ----------

def _blank_bands(image: Image.Image, rules: SliceRules) -> list[tuple[int, int]]:
    """整列沒有字的空白帶（起列, 迄列）。"""
    gray = image.convert("L")
    width, height = gray.size
    if width < 2:
        return []
    window = max(1, min(rules.window, width - 1))
    blank = np.zeros(height, dtype=bool)
    for top in range(0, height, _BAND_CHUNK_ROWS):
        bottom = min(height, top + _BAND_CHUNK_ROWS)
        rows = np.asarray(gray.crop((0, top, width, bottom)), dtype=np.int16)
        edges = np.abs(np.diff(rows, axis=1)) > rules.edge_jump
        running = np.concatenate([np.zeros((bottom - top, 1), dtype=np.int32), edges.cumsum(axis=1, dtype=np.int32)], axis=1)
        densest = (running[:, window:] - running[:, :-window]).max(axis=1)
        blank[top:bottom] = densest <= rules.blank_max_edges
    bands: list[tuple[int, int]] = []
    start: Optional[int] = None
    for row in range(height):
        if blank[row] and start is None:
            start = row
        if start is not None and (not blank[row] or row == height - 1):
            end = row if not blank[row] else row + 1
            if end - start >= rules.blank_min_rows:
                bands.append((start, end))
            start = None
    return bands


def _cut_at(height: int, cuts: list[tuple[int, bool]], rules: SliceRules, scale: float = 1.0) -> list[Slice]:
    """照刀口（列, 是不是落在空白帶）排出每一塊；硬切的刀口兩邊各多帶幾列。"""
    pieces: list[Slice] = []
    previous, previous_clean = 0, True
    for row, clean in cuts + [(height, True)]:
        pieces.append(Slice(
            top=previous if previous_clean else max(0, previous - rules.overlap_rows),
            bottom=row if clean else min(height, row + rules.overlap_rows),
            scale=scale, clean_top=previous_clean, clean_bottom=clean,
        ))
        previous, previous_clean = row, clean
    return pieces


def _best_band(bands: list[tuple[int, int]], low: int, high: int) -> Optional[int]:
    """中心落在 [low, high] 的空白帶裡最寬的那一條的中心列；一樣寬就挑比較下面的（塊數少一點）。"""
    options = [(end - start, (start + end) // 2) for start, end in bands if low <= (start + end) // 2 <= high]
    return max(options)[1] if options else None


# ---------- 一個畫面大小：放大、分格 ----------

def _cut_costs(boundary: np.ndarray, beside: np.ndarray) -> np.ndarray:
    """每個刀口會切過幾個筆畫像素 → 第 i 個值是刀下在第 i 與 i+1 個像素之間的。

    `boundary[i]`：橫跨第 i、i+1 個像素的筆畫邊緣數（筆畫碰到刀口），左右各一個刀口的也加進來，擦過也算；
    `beside[i]`：第 i 排像素上順著刀走的筆畫邊緣數。直刀切過一道橫筆時，只會在刀兩側那兩排留下這種邊緣，所以兩種都要算。
    """
    cost = boundary.astype(np.int64)
    cost[1:] += boundary[:-1]
    cost[:-1] += boundary[1:]
    return cost + beside[:-1] + beside[1:]


def _choose_cuts(costs: np.ndarray, length: int, parts: int, rules: SliceRules) -> list[tuple[int, bool]]:
    """把 [0, length) 分成 `parts` 段的刀口（位置, 乾不乾淨）。每刀從等分位置最多挪 `tile_reach` 段長、一段最長不超過
    等分的 `_TILE_GROWTH` 倍；挑切過的筆畫最少的位置（見 `_middle_of_cheapest`）。一個筆畫都沒切到才算乾淨。

    `costs[i]` 是刀下在第 i 與 i+1 個像素之間（位置 i+1）切過的筆畫數（`_cut_costs`）。
    """
    nominal = length / parts
    reach = max(1, int(nominal * rules.tile_reach))
    longest = int(nominal * _TILE_GROWTH)
    cuts: list[tuple[int, bool]] = []
    previous = 0
    for k in range(1, parts):
        ideal = round(nominal * k)
        low = min(length - 1, max(previous + 1, ideal - reach, length - (parts - k) * longest))
        high = max(low, min(length - 1, ideal + reach, previous + longest))
        positions = np.arange(low, high + 1)
        best = _middle_of_cheapest(positions, costs[positions - 1], ideal)
        cuts.append((best, bool(costs[best - 1] == 0)))
        previous = best
    return cuts


def _middle_of_cheapest(positions: np.ndarray, costs: np.ndarray, ideal: int) -> int:
    """成本最低的位置常常連成一段（欄與欄之間的空隙）：挑最寬的那一段、一樣寬挑離等分近的，刀下在那一段正中間，
    兩邊的字都離刀口有一點距離（貼著刀口的字讀字模型容易讀錯）。"""
    cheapest = costs == costs.min()
    edges = np.flatnonzero(np.diff(np.concatenate(([0], cheapest.astype(np.int8), [0]))))
    runs = list(zip(edges[::2], edges[1::2]))               # 每一段的 [起, 迄)（索引）
    start, end = max(runs, key=lambda run: (run[1] - run[0], -abs((run[0] + run[1] - 1) / 2 + positions[0] - ideal)))
    return int(positions[(start + end - 1) // 2])


def _grid_shape(width: int, height: int, scale: float, rules: SliceRules) -> tuple[int, int]:
    """幾欄幾列：放大後每格不超過 `tile_pixels` 的最少塊數（最多多兩塊），格子太細長的不要，同樣塊數挑最方正的。"""
    need = min(rules.max_pieces, math.ceil(width * height * scale * scale / rules.tile_pixels))

    def squareness(shape: tuple[int, int]) -> float:
        return abs(math.log((width / shape[0]) / (height / shape[1])))

    shapes = [(cols, rows) for cols in range(1, rules.max_pieces + 1) for rows in range(1, rules.max_pieces + 1)
              if need <= cols * rows <= min(need + 2, rules.max_pieces)]
    fitting = [shape for shape in shapes if squareness(shape) <= math.log(3)]
    return min(fitting or shapes or [(need, 1)], key=lambda shape: (shape[0] * shape[1], squareness(shape)))


def _screen_plan(image: Image.Image, rules: SliceRules) -> SlicePlan:
    """一個畫面大小的圖：放大 `screen_scale` 倍，放大後太大就分格，刀口挪到切過的筆畫最少的位置。"""
    width, height = image.size
    scale = rules.screen_scale
    if scale <= 1.0 or width * height * scale * scale <= rules.tile_pixels or min(width, height) < 3:
        return SlicePlan((Slice(0, height, scale=max(scale, 1.0)),))
    cols, rows = _grid_shape(width, height, scale, rules)
    gray = np.asarray(image.convert("L"), dtype=np.int16)
    across = np.abs(np.diff(gray, axis=1)) > rules.edge_jump      # (高, 寬-1)：左右相鄰差很大
    down = np.abs(np.diff(gray, axis=0)) > rules.edge_jump        # (高-1, 寬)：上下相鄰差很大
    # 直刀整條切過整個圖高；橫刀在每一欄裡各自找（各欄字的行位不同）
    col_cuts = _choose_cuts(_cut_costs(across.sum(axis=0), down.sum(axis=0)), width, cols, rules)
    xs = [(0, True)] + col_cuts + [(width, True)]
    pad = rules.overlap_rows
    pieces: list[Slice] = []
    for (left, clean_left), (right, clean_right) in zip(xs, xs[1:]):
        row_costs = _cut_costs(down[:, left:right].sum(axis=1), across[:, left:max(left, right - 1)].sum(axis=1))
        ys = [(0, True)] + _choose_cuts(row_costs, height, rows, rules) + [(height, True)]
        for (top, clean_top), (bottom, clean_bottom) in zip(ys, ys[1:]):
            pieces.append(Slice(
                top=top if clean_top else max(0, top - pad), bottom=bottom if clean_bottom else min(height, bottom + pad),
                left=left if clean_left else max(0, left - pad), right=right if clean_right else min(width, right + pad),
                scale=scale, clean_top=clean_top, clean_bottom=clean_bottom, clean_left=clean_left, clean_right=clean_right,
            ))
    return SlicePlan(tuple(pieces[:rules.max_pieces]), truncated=len(pieces) > rules.max_pieces)


# ---------- 對外 ----------

def plan_slices(image: Image.Image, rules: Optional[SliceRules] = None) -> SlicePlan:
    """這張圖要分成哪幾塊。一個畫面大小以內放大、太大就分格；橫的高解析度畫面整張縮小；更長的切在空白帶，找不到才硬切並留重疊。"""
    rules = rules or SliceRules()
    width, height = image.size
    pixels = width * height
    if pixels <= rules.whole_max_pixels:
        return _screen_plan(image, rules)
    if height <= width * rules.one_screen_ratio:
        return SlicePlan((Slice(0, height, scale=math.sqrt(rules.whole_max_pixels / pixels)),))
    bands = _blank_bands(image, rules)
    max_rows = max(200, rules.slice_target_pixels // max(1, width))
    cuts: list[tuple[int, bool]] = []
    top = 0
    while height - top > max_rows:
        row = _best_band(bands, top + max_rows // 2, top + max_rows)
        cuts.append((row, True) if row is not None else (top + max_rows, False))
        top = cuts[-1][0]
    pieces = _cut_at(height, cuts, rules)
    return SlicePlan(tuple(pieces[:rules.max_pieces]), truncated=len(pieces) > rules.max_pieces)


def plan_halves(image: Image.Image, rules: Optional[SliceRules] = None, *, scale: float = 1.0) -> SlicePlan:
    """分成上下兩塊：刀下在中段最寬的空白帶，中段沒有空白帶就從正中間硬切並留重疊。
    `scale` 給原本那一塊的倍率：每塊只剩一半大，照原本的倍率一定放得下。"""
    rules = rules or SliceRules()
    height = image.height
    row = _best_band(_blank_bands(image, rules), int(height * 0.3), int(height * 0.7))
    cut = (row, True) if row is not None else (height // 2, False)
    return SlicePlan(tuple(_cut_at(height, [cut], rules, scale)))


def render(image: Image.Image, piece: Slice, *, quality: int = 92) -> bytes:
    """照計畫切出一塊、縮放，轉成 JPEG（用高品質的縮放，字的邊緣才不會糊掉）。"""
    crop = image.crop(piece.box(image.width))
    if piece.scale != 1.0:
        size = (max(1, round(crop.width * piece.scale)), max(1, round(crop.height * piece.scale)))
        crop = crop.resize(size, Image.LANCZOS)
    out = BytesIO()
    crop.save(out, format="JPEG", quality=quality)
    return out.getvalue()
