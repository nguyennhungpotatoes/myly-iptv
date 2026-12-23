# MyLy IPTV

Hệ thống tự động tổng hợp, lọc trùng và kiểm tra độ ổn định danh sách phát IPTV do MyLy TV duy trì, ưu tiên khả năng vận hành thực tế trên các thiết bị cũ — đặc biệt là **Android 4.4.4 KitKat (API 19)** như **Asanzo 32E800, các sản phẩm TV Android đồ cổ**.

## Thông tin dự án

Dự án tự động thu thập, chuẩn hóa mã hóa UTF-8, loại bỏ liên kết trùng lặp/lỗi và xuất ra **3 đường link** phục vụ từng nhóm thiết bị:

- **Đường link tổng hợp (`all.m3u`):** Tất cả kênh còn sống sau khi kiểm tra truy cập và khử trùng lặp; không giới hạn số luồng trùng tên.
- **Đường link tối ưu Android 4.4.4 KitKat (`android44.m3u`):** Giữ nguyên đường dẫn đã tích hợp trong ứng dụng **MyLy TV**, cân bằng giữa số lượng kênh và độ tương thích trên API 19; tối đa 2 luồng mỗi tên kênh.
- **Đường link chỉ HTTP (`http-only.m3u` — Siêu tối ưu Android 4.4.4 KitKat):** Chỉ giữ luồng `http://` từ danh sách Android 4.4.4 nhằm tránh lỗi TLS/chứng chỉ trên thiết bị cũ hoặc ROM rút gọn.

> Lưu ý vận hành: Danh sách nguồn đầu vào được quản lý nội bộ trong quy trình tổng hợp và không công bố trực tiếp trong tài liệu nhằm giữ sự ổn định cho hệ thống.

## Đường link cố định

- **Tổng hợp:** `https://raw.githubusercontent.com/nguyennhungpotatoes/myly-iptv/main/all.m3u`
- **Tối ưu Android 4.4.4:** `https://raw.githubusercontent.com/nguyennhungpotatoes/myly-iptv/main/android44.m3u`
- **Chỉ HTTP:** `https://raw.githubusercontent.com/nguyennhungpotatoes/myly-iptv/main/http-only.m3u`

Dán link phù hợp trực tiếp vào ứng dụng MyLy TV trên tivi.

## Tương thích thiết bị cũ

Bản `android44.m3u` được giữ tối đa 2 luồng mỗi tên kênh; `all.m3u` không áp dụng giới hạn này. `http-only.m3u` chỉ lấy các luồng HTTP đã qua kiểm tra tương thích.

- Tối ưu cho Android 4.4.4 KitKat (API 19), hạn chế header/thuộc tính lạ dễ làm văng parser cũ.
- Ưu tiên luồng phản hồi nhanh, giảm tình trạng treo giao diện khi dò danh sách trên TV RAM thấp.
- Hỗ trợ cơ chế dự phòng giữa các lớp danh sách để người dùng chuyển nhanh khi một luồng gặp sự cố.

## Miễn trừ trách nhiệm

- Dự án chỉ đóng vai trò công cụ kỹ thuật tổng hợp và định dạng lại danh sách phát; tác giả **không lưu trữ, phát lại trực tiếp hay sở hữu bản quyền** đối với nội dung truyền hình từ các đường dẫn bên thứ ba.
- Tính khả dụng, tốc độ đường truyền, lịch phát sóng và chất lượng từng kênh phụ thuộc hoàn toàn vào máy chủ gốc cũng như nhà mạng tại thời điểm xem (đặc biệt trên thiết bị cũ có thể phát sinh lỗi do giới hạn phần cứng/TLS).
- Người dùng tự chịu trách nhiệm khi sử dụng danh sách phát và tuân thủ quy định pháp luật, điều khoản dịch vụ tại địa phương.
