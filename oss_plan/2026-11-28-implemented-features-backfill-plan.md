# 기구현 기능 사후 태스크 백필 기록 (Implemented Features Backfill Plan)

> **Note:** 이 문서는 이미 코드베이스에 구현·테스트까지 완료되었으나, `oss_plan/` 폴더에 대응하는 `-plan.md` 태스크 체크리스트가 빠져 있던 4개 영역을 사후 정리한 기록이다.

**Goal:** [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md) 및 실제 코드베이스(`src/`, `tests/`)에 존재하는 기구현 기능들의 파일 위치, 인터페이스, 테스트 자산을 `oss_plan/`에서 일관되게 추적한다.

**Related:**
- 현황 총괄표: [`oss_plan/implementation_status.md`](implementation_status.md)
- 잔여 갭 마감 계획: [`oss_plan/2026-11-28-scenario-gap-closure-plan.md`](2026-11-28-scenario-gap-closure-plan.md)

---

### Area A: 비전 파이프라인 (3D 안면 인식, YOLOv8 객체 인식, 다중 카메라 서비스)

**Files:**
- Created: `src/reachy_mini_conversation_app/camera_service.py` (`CameraService` 싱글톤 — USB 웹캠 / 로봇 카메라 / 시뮬레이터 HUD 폴백, MJPEG 스트림)
- Created: `src/reachy_mini_conversation_app/vision_config.py` (`VisionConfig` — `.vision_settings.json` 영속화, 등록 사용자 이름/설명)
- Created: `src/reachy_mini_conversation_app/vision/face_detector_3d.py` (`Face3DDetector`, `Face3DCoordinates` — IPD `0.063m`·얼굴폭 `0.14m` 기반 핀홀 3D 좌표/각도 추정)
- Created: `src/reachy_mini_conversation_app/vision/yolo_detector.py` (`YOLODetector`, `COCO_KO_TRANSLATIONS` — YOLOv8n 지연 로딩 + 80종 한국어 번역)
- Created: `src/reachy_mini_conversation_app/tools/detect_face.py` (`DetectFace` — 3D 얼굴 탐지 + `look_at_world_pose` 시선 정렬)
- Created: `src/reachy_mini_conversation_app/tools/detect_objects.py` (`DetectObjects` — 사물/사람 인식 및 한국어 개수 요약)
- Modified: `src/reachy_mini_conversation_app/tools/camera.py`, `console.py` (`/api/camera/*`, `/api/vision/*`), `profiles/desk_companion_ko/profile.md`
- Tests: `tests/test_face_detector_3d.py`, `tests/test_yolo_detector.py`

**Completed Steps:**
- [x] `CameraService` 다중 입력 소스 및 시뮬레이터 HUD 가상 프레임 폴백 구현
- [x] `Face3DDetector` 3D 공간 좌표 계산 및 `DetectFace` 도구(`look_at_world_pose` + `GotoQueueMove`) 구현
- [x] `YOLODetector` COCO 한국어 매핑 및 `DetectObjects` 도구 구현
- [x] 웹 UI 비전 설정·카메라 소스 전환·얼굴 인식 테스트(`/api/vision/test-face`) 엔드포인트 연동
- [x] 단위 테스트(`test_face_detector_3d.py`, `test_yolo_detector.py`) 작성 및 통과

---

### Area B: Google Calendar OAuth 2.0 일정 브리핑 (경량 ICS 대체 선행 구현)

**Files:**
- Created: `src/reachy_mini_conversation_app/calendar_service.py` (`GoogleCalendarService` — OAuth 2.0 브라우저 인증, `.google_token.json`, 미인증/만료 시 `DEFAULT_SCHEDULE_EVENTS` 폴백)
- Created: `src/reachy_mini_conversation_app/tools/get_schedule.py` (`GetSchedule` — `today`/`tomorrow`/`YYYY-MM-DD` 일정 조회 도구)
- Modified: `src/reachy_mini_conversation_app/console.py` (`/api/calendar/status`, `/auth-url`, `/oauth2callback`, `/set-token`, `/logout`, `/events`), `.env.example`, `profiles/desk_companion_ko/profile.md`
- Tests: `tests/test_get_schedule.py`

**Completed Steps:**
- [x] `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` 및 로컬 `credentials.json` 지원
- [x] 웹 UI OAuth 팝업 인증 콜백(`/api/calendar/oauth2callback`) 및 토큰 관리 구현
- [x] 미인증·401·오류 시 무중단 데모용 기본 일정(`DEFAULT_SCHEDULE_EVENTS`) 폴백 구현
- [x] `get_schedule` 도구 및 `desk_companion_ko` 아침/일정 브리핑 지침 연동
- [x] 단위 테스트(`test_get_schedule.py`) 작성 및 통과

---

### Area C: 로컬 음향 웨이크워드 구현 체크리스트 (`2026-10-27-wake-word-design.md` 대응)

**Spec:** [`oss_plan/2026-10-27-wake-word-design.md`](2026-10-27-wake-word-design.md)

**Files:**
- Created: `src/reachy_mini_conversation_app/audio/wake_word.py` (`WakeWordEngine` Protocol, `WakeWordListener`, `matches_wake_phrase` 이동 및 재수출)
- Created: `src/reachy_mini_conversation_app/audio/wake_engines.py` (`OpenWakeWordEngine`, `MockWakeEngine`, `create_wake_engine`)
- Created: `src/reachy_mini_conversation_app/audio/models/reachy_mini_v4.onnx` (+ `.onnx.data`, `README.md`)
- Modified: `src/reachy_mini_conversation_app/config.py`, `openai_realtime.py`(re-export), `gemini_realtime.py`(`enter_local_standby`/`exit_local_standby`/`request_local_standby`), `console.py`(`_try_create_wake_listener`/`_on_wake_detected`/`_local_standby` 루프 가드), `main.py`(`go_to_sleep_action` Path 1), `pyproject.toml`(`openwakeword`, `onnxruntime>=1.28` 오버라이드), `.env.example`
- Tests: `tests/test_wake_word.py`, `tests/test_wake_glue.py`, `tests/test_standby.py`

**Completed Steps:**
- [x] `WakeWordEngine` Protocol 및 `WakeWordListener`(논블로킹 `feed`, 스테레오→모노 1D 평탄화, 16 kHz 리샘플, 1280샘플 청킹, 3초 쿨다운, `call_soon_threadsafe`) 구현
- [x] `OpenWakeWordEngine` (`reachy_mini_v4.onnx`, 임계값 `0.9997`) 및 `MockWakeEngine` 구현 + lazy `engine_factory` 로딩으로 시작 시 네이티브 세그폴트 완화
- [x] `GeminiRealtimeHandler` 로컬 스탠바이(`request_local_standby` fire-and-forget 데드락 방지) 및 `console.py` 기상 시 `mm.start()` + `enable_motors()` + `wake_up()` + `enable_wobbling()` 연동
- [x] 단위·글루 테스트(`test_wake_word.py`, `test_wake_glue.py`) 작성 및 실기 검증 완료

---

### Area D: 오디오 입력 장치 선택, 노이즈 게이트 및 재생 파이프라인 안정화

**Files:**
- Created: `src/reachy_mini_conversation_app/audio_service.py` (`AudioDeviceService` — OS별 GStreamer `wasapi2src`/`osxaudiosrc`/`pulsesrc` 마이크 열거·캡처, 소프트웨어 노이즈 게이트, 피크 정규화)
- Created: `src/reachy_mini_conversation_app/audio/playback_pipeline.py` (`pin_playback_mixer_caps` — GStreamer 1.28 `audiomixer` 출력 caps 고정 워크어라운드)
- Modified: `src/reachy_mini_conversation_app/console.py` (`/api/audio/*`, `record_loop` 내 `AudioDeviceService` 연동 및 `pin_playback_mixer_caps` 호출)
- Tests: `tests/test_audio_service.py`

**Completed Steps:**
- [x] OS별 물리 마이크 장치 목록 조회 및 런타임 동적 전환(`select_device`) 구현
- [x] RMS 기반 소프트웨어 노이즈 게이트(`_gate_hold_time_s=0.35`) 및 클리핑 방지 정규화(`target_peak=0.70`) 구현
- [x] 시뮬레이터/로컬 재생 환경 GStreamer segfault 회피용 `pin_playback_mixer_caps` 적용
- [x] 단위 테스트(`test_audio_service.py`) 작성 및 통과
