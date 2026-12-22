# myly-iptv

Playlist IPTV tự động cập nhật mỗi ngày, tối ưu riêng cho tivi **Asanzo 32E800 (Android 4.4.4 / API 19)** chạy app [`thisisfaizi/tv-channels`](https://github.com/thisisfaizi/tv-channels) v1.7.0.

## Đường link cố định

Dán trực tiếp vào app trên tivi:

| Playlist | Link raw |
|---|---|
| Đầy đủ (HTTP + HTTPS) | `https://raw.githubusercontent.com/nguyennhungpotatoes/myly-iptv/main/android44.m3u` |
| Chỉ HTTP | `https://raw.githubusercontent.com/nguyennhungpotatoes/myly-iptv/main/http-only.m3u` |

Ưu tiên `android44.m3u`. Bản `http-only.m3u` dành cho trường hợp tivi xử lý TLS kém hoặc mạng chập chờn — kênh `http://` bỏ được bước bắt tay TLS nên mở nhanh hơn hẳn.

## Cách hoạt động

Mỗi ngày lúc **02:00 sáng giờ Việt Nam** (19:00 UTC, sau lịch chạy 01:00 của `khanh71`), GitHub Actions sẽ:

1. Clone `khanh71/All-In-One-IPTV`, đọc tĩnh các file `.py`, `.yml`, `.json`, `.txt`, `.sh` và các dòng header `#EXTM3U-SOURCE:` trong `.m3u` để tự phát hiện **toàn bộ nguồn đầu vào** — kể cả nguồn đang bật, nguồn bị comment/tắt, và URL được ghép từ biến trong Python. Không chạy, không `import`, không `eval` bất kỳ mã nào tải từ repo nguồn; chỉ đọc bằng regex và `ast`.
2. Tải kiểm tra từng nguồn, gộp và khử trùng toàn bộ kênh.
3. Kiểm tra từng kênh có thật sự phát được trên Android 4.4.4: quét sâu 2 lớp HLS (master → media playlist), loại DRM/`#EXT-X-KEY`, loại fMP4/`.m4s`/`#EXT-X-MAP`, loại codec HEVC/AV1/AC-3/Opus, loại kênh chết và kênh dùng header kiểu VLC.
4. Chấm điểm, xếp `http://` lên trước, ưu tiên phân đoạn `.ts` và độ phân giải 480p–720p, giữ tối đa 2 luồng/kênh.
5. Ghi lại `android44.m3u` và `http-only.m3u`, chỉ commit khi nội dung thật sự thay đổi.

Nếu một lần chạy không tìm được kênh nào hợp lệ, script sẽ **không ghi đè** 2 file đang có — playlist cũ được giữ nguyên.

## Tùy chỉnh ngay trên web GitHub

Mở `update.py`, mọi thứ cần sửa đều nằm trong khối cấu hình ở đầu file.

**Thêm nguồn riêng** — thêm URL vào `EXTRA_SOURCES`:

```python
EXTRA_SOURCES = [
    "https://raw.githubusercontent.com/khanh71/All-In-One-IPTV/main/http-iptv.m3u",
    "https://nguon-cua-ban.example.com/list.m3u",
]
```

**Ghim một kênh** để nó luôn có mặt và luôn được xếp đầu nhóm — thêm vào `PINNED_CHANNELS`:

```python
PINNED_CHANNELS = [
    {"name": "VTV2", "group": "VTV", "tvg_id": "vtv2hd", "tvg_logo": "",
     "url": "http://125hvt.ddns.net:21585/vtv2/playlist.m3u8"},
]
```

Kênh ghim được cộng 30 điểm, được miễn `BLOCK_DOMAINS`, và được **bảo vệ**: nếu lần kiểm tra từ IP nước ngoài của GitHub Actions thất bại (timeout, SSL, HTTP lỗi) thì kênh vẫn được giữ lại, vì nó vẫn phát tốt từ Việt Nam.

**Chặn nguồn hoặc tên miền xấu** — `BLOCK_SOURCES` (chặn cả nguồn đầu vào) và `BLOCK_DOMAINS` (chặn kênh theo tên miền). Mặc định đã chặn `freem3u.xyz` (hay trả 502) và `dethich.pw` (redirect VieNow tách track + token động).

Sau khi sửa, workflow tự chạy lại vì `push` có thay đổi `update.py`; hoặc vào tab **Actions** → *Update IPTV playlists* → **Run workflow**.

### Về `FALLBACK_SOURCES`

Để trống là bình thường: bước tự khám phá đã lo phần lớn trường hợp. Danh sách này chỉ dùng khi clone repo nguồn thất bại hoặc không tìm thấy nguồn nào. Muốn có lưới an toàn, chạy `python update.py` một lần trên máy — cuối log sẽ in ra khối `FALLBACK_SOURCES` gợi ý với đúng những nguồn thật sự trả `#EXTM3U` hợp lệ, dán vào là xong.

## Lưu ý về IP nước ngoài

GitHub Actions chạy trên hạ tầng nước ngoài, nên một số kênh Việt Nam bị geo-block hoặc timeout từ đó dù vẫn phát tốt trong nước. Đó là lý do `PINNED_CHANNELS` tồn tại và có cơ chế bảo vệ riêng. Nếu playlist ra ít kênh hơn mong đợi, hãy chạy thử `python update.py` trên máy ở Việt Nam để so sánh — máy trong nước sẽ thấy nhiều kênh sống hơn.

## Chạy thủ công trên máy

```bash
python update.py
```

Cần Python 3.10+, `git` và `curl` trong PATH (trên Windows script tự dùng `curl.exe`). Script in ra bảng phân tích từng nguồn, bảng lý do loại kênh, số kênh của 2 file đầu ra và 20 dòng đầu của `android44.m3u`.

Chỉ cần commit và push khi bạn đã xem kết quả:

```bash
git add update.py .github/workflows/update.yml README.md android44.m3u http-only.m3u
git commit -m "feat: tự động đồng bộ nguồn IPTV cho Android 4.4.4"
git push origin main
```
