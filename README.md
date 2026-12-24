# 서록 (書錄) — 단독 배포 패키지

각 사용자가 자기 폰에 개인 독서 기록을 저장하면서, **YES24 실시간 책 검색·600px 고화질 표지·실제 책등**까지 함께 쓸 수 있는 무료 서버 배포용 폴더입니다.

## 배포 순서 (3단계)
1. **GitHub**에 새 저장소(`seorok`)를 만들고 이 폴더 안 파일 전체를 업로드합니다.
2. **Render**(`https://render.com`)에 GitHub 계정으로 로그인 → **New + → Web Service** → `seorok` 저장소 선택
3. 설정 확인 후 **Deploy Web Service** 클릭 (무료 플랜, `render.yaml` 자동 인식)
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --timeout 60`

## 사용 팁
- 각자의 책·구절·캘린더 기록은 **각자 폰(브라우저 저장소)**에만 저장되므로 서로 섞이지 않습니다.
- 폰이나 브라우저를 바꿀 때를 대비해 주기적으로 앱 상단 `⋯ → 백업 저장 (.json)`을 받아 두세요.
- 무료 플랜은 15분 동안 접속이 없으면 잠시 절전 모드로 들어가며, 다시 열 때 20~30초 정도 깨어나는 시간이 걸립니다.
