"""固定业务映射；顺序即界面显示顺序。"""

APP_VERSION = "2.0.1"

CHANNELS: dict[str, str] = {
    "天猫": "TM", "私域": "SY", "抖音直播": "DZ", "抖音商品卡": "DS",
    "唯品": "WP", "小红书": "XH", "京东POP": "JP", "京东自营": "JZ",
}
METHODS: dict[str, str] = {"AI生成": "A", "实拍": "S", "混剪(AI+实拍)": "H"}
VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".flv", ".webm", ".wmv", ".ts", ".mpg", ".mpeg"}
)
IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".heic", ".avif"}
)
TARGET_KINDS: dict[str, str] = {"video_file": "V", "image_folder": "P", "image_file": "P"}
KIND_LABELS: dict[str, str] = {"video_file": "视频", "image_folder": "图片夹", "image_file": "单图"}
