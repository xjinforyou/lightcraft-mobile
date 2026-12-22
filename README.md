# LightCraft Mobile Gateway

Synology NAS에서 도는 사진 편집 게이트웨이. 휴대폰 브라우저에서 NAS 원본 사진을
Lightroom Mobile처럼 보고 편집한다. 현재 버전은 v53이다.

- `server.py` — 게이트웨이 서버 (Python 표준 라이브러리 + Pillow, exiftool, LibRaw)
- `ui.html` — 휴대폰 편집 화면 (서버가 그대로 서빙한다)
- `docker-compose.yml` / `Dockerfile` — NAS Container Manager용 실행 설정
- `.env.example` — 설정 예시. 복사해서 `.env`로 만든다

## 설치 (NAS)

1. 이 폴더를 NAS에 올린다.
2. `.env.example`을 `.env`로 복사하고 값을 채운다.
   - `ADMIN_TOKEN`: 이 앱 전용으로 새로 정하는 비밀번호. NAS 비밀번호가 아니고
     사용자 이름도 없다. 길고 무작위한 문자열로 정한다.
   - `PHOTOS_PATH`: 원본 사진 폴더의 실제 NAS 경로
     (`/volume<N>/homes/<DSM계정>/...` 형태. File Station의 `/home/...` 아님).
   - `.env`는 Git에 올리지 않는다.
3. Container Manager에서 이 폴더로 프로젝트를 만들고 실행한다.
4. 휴대폰에서 Tailscale을 켜고 `http://<NAS의 Tailscale 주소>:8787` 로 접속한다.
   공유기 포트포워딩은 하지 않는다.
5. 처음 접속한 기기는 관리자 토큰으로 승인해야 한다. 승인된 기기만 자동 로그인된다.

## 업데이트

`server.py`와 `ui.html`만 덮어쓰고 프로젝트를 재시작한다. `.env`는 건드리지 않는다.
`http://<주소>:8787/health` 에서 버전이 바뀌었는지 확인한다.

## 메모

- 원본 사진 폴더는 읽기 전용으로 마운트된다. 편집 결과는 JPEG 내보내기와
  XMP 큐(`data/xmp-queue`)로 나간다.
- 사진 목록과 썸네일은 NAS의 `data` 폴더에 캐시된다. 처음 한 번은 전체 스캔이 돈다.
- 내보내기 품질은 v48 방식(카메라 내장 JPEG 우선, 부족할 때만 LibRaw 현상)을 쓴다.
