# `oss_plan/` 설계·계획 대비 코드베이스 구현 현황

[`oss_plan/`](.) 내 설계·계획 문서 20편과 [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md), 그리고 현재 코드베이스(`src/`, `profiles/`, `tests/`, `docs/`, `scripts/`)를 대조 검토해 **구현 완료 / 부분 구현·잔여 갭 / 미구현 / 계획 외 추가 구현** 항목을 정리한 문서입니다.

- **기구현 기능 사후 태스크 기록**: [`2026-11-28-implemented-features-backfill-plan.md`](2026-11-28-implemented-features-backfill-plan.md)
- **시나리오 기준 잔여 갭 마감 계획**: [`2026-11-28-scenario-gap-closure-plan.md`](2026-11-28-scenario-gap-closure-plan.md)

---

## 1. 구현 완료 (✅)

| 구분 | 계획 문서 (`oss_plan/`) | 계획 내용 | 현재 구현 위치 및 검증 근거 |
| :--- | :--- | :--- | :--- |
| **OpenAI 한국어 음성 백엔드** | [openai-korean-voice-baseline-design.md](2026-08-01-openai-korean-voice-baseline-design.md) | `OpenAIRealtimeHandler` 서브클래스, 24 kHz 양방향 리샘플링, OpenAI 보이스 카탈로그, `CONVERSATION_BACKEND=openai` | [openai_realtime.py](../src/reachy_mini_conversation_app/openai_realtime.py), [config.py](../src/reachy_mini_conversation_app/config.py), [main.py](../src/reachy_mini_conversation_app/main.py), [test_openai_realtime.py](../tests/test_openai_realtime.py) |
| **한국어 데스크 동반자 페르소나** | [korean-desk-companion-design.md](2026-07-27-korean-desk-companion-design.md) | `profiles/desk_companion_ko/profile.md`, `REALTIME_TRANSCRIPTION_LANGUAGE=ko` 기본값, 존댓말·브리핑·뽀모도로·수면 규칙 | [profile.md](../profiles/desk_companion_ko/profile.md), [config.py](../src/reachy_mini_conversation_app/config.py#L247-L250) |
| **데몬 연결 대상 `.env` 선택** | [daemon-connection-env-design.md](2026-08-01-daemon-connection-env-design.md) | `REACHY_MINI_HOST` (`sim`/`localhost`→`localhost_only`, IP→`network`), `REACHY_MINI_PORT`, `resolve_daemon_connection()` | [config.py](../src/reachy_mini_conversation_app/config.py#L112-L140), [main.py](../src/reachy_mini_conversation_app/main.py#L162-L167), [test_daemon_connection.py](../tests/test_daemon_connection.py) |
| **원격 데몬 자동 기동 (opt-in)** | [daemon-autostart-plan.md](2026-08-01-daemon-autostart-plan.md) | `REACHY_MINI_AUTO_START_DAEMON=1`일 때 `stopped` 원격 데몬 자동 시작 및 폴링 + 기동 직후 연결 재시도 | [daemon_autostart.py](../src/reachy_mini_conversation_app/daemon_autostart.py), [main.py](../src/reachy_mini_conversation_app/main.py#L168-L201), [test_daemon_autostart.py](../tests/test_daemon_autostart.py) |
| **종료 시 자연스러운 슬립** | [sleep-on-exit-design.md](2026-08-01-sleep-on-exit-design.md) | `Ctrl+C` / Windows `SIGBREAK` 종료 시 취침 모션 (`REACHY_MINI_SLEEP_ON_EXIT=1`), 대시보드 중지는 미취침 유지 | [main.py](../src/reachy_mini_conversation_app/main.py#L472-L500), [test_sleep_on_exit.py](../tests/test_sleep_on_exit.py) |
| **OpenAI 스탠바이 ↔ 웨이크 루프** | [standby-wake-loop-design.md](2026-08-01-standby-wake-loop-design.md) | `enter_standby()`/`wake_from_standby()`, `ServerVad(create_response=False)`, `REACHY_MINI_WAKE_PHRASES` 전사 매칭, 수면 중 `Ctrl+C` 중복 취침 생략 | [openai_realtime.py](../src/reachy_mini_conversation_app/openai_realtime.py#L155-L357), [wake_word.py](../src/reachy_mini_conversation_app/audio/wake_word.py#L41-L70), [test_standby.py](../tests/test_standby.py) |
| **DoA 음원 방향 추적 및 화자 시선** | [doa-sound-gaze-design.md](2026-08-01-doa-sound-gaze-design.md) | `SoundDirectionWatcher`, `SpeakerGaze`(15°·1.5초 쿨다운·얼굴추적 양보·10회 실패 시 자가 종료), OpenAI 웨이크 직후 화자 시선 | [sound_direction.py](../src/reachy_mini_conversation_app/sound_direction.py), [main.py](../src/reachy_mini_conversation_app/main.py#L401-L420), [test_sound_direction.py](../tests/test_sound_direction.py) |
| **Gemini Live 실시간 백엔드** | [gemini-realtime-design.md](2026-10-23-gemini-realtime-design.md), [gemini-realtime-plan.md](2026-10-23-gemini-realtime-plan.md) | `GeminiRealtimeHandler(ConversationHandler)`, 오디오 왕복·전사·끼어들기·도구 병렬 배칭·지수 백오프 재연결·`console.py` 가드 2곳 | [gemini_realtime.py](../src/reachy_mini_conversation_app/gemini_realtime.py), [console.py](../src/reachy_mini_conversation_app/console.py#L641-L654), [test_gemini_realtime.py](../tests/test_gemini_realtime.py) 외 3개 테스트 |
| **로컬 음향 웨이크워드 + Gemini 스탠바이 글루** | [wake-word-design.md](2026-10-27-wake-word-design.md) | `WakeWordEngine` Protocol, `WakeWordListener`(feed/워커/지연 로드), `OpenWakeWordEngine`(`reachy_mini_v4.onnx`), `MockWakeEngine`, Gemini 로컬 스탠바이 연동 | [wake_word.py](../src/reachy_mini_conversation_app/audio/wake_word.py), [wake_engines.py](../src/reachy_mini_conversation_app/audio/wake_engines.py), [console.py](../src/reachy_mini_conversation_app/console.py#L184-L252), [test_wake_word.py](../tests/test_wake_word.py), [test_wake_glue.py](../tests/test_wake_glue.py) |
| **날씨 안내** | [first-submission-roadmap-design.md](2026-08-04-first-submission-roadmap-design.md) | HF Tool Space(`pollen-robotics/reachy-mini-weather-tool`) 활용 | [tool_spaces.py](../src/reachy_mini_conversation_app/tool_spaces.py#L103-L123), [profile.md](../profiles/desk_companion_ko/profile.md#L20) |
| **시뮬레이션 온보딩·실행 스크립트** | [first-submission-roadmap-design.md](2026-08-04-first-submission-roadmap-design.md) | 시뮬레이터 재현 가이드 및 원클릭 실행 환경 | [SIM-ONBOARDING.md](../SIM-ONBOARDING.md), [run_sim_mujoco.ps1](../run_sim_mujoco.ps1), [run_sim_mujoco.sh](../run_sim_mujoco.sh) |

---

## 2. 부분 구현 / 알려진 잔여 갭 (⚠️)

| 구분 | 계획 문서 (`oss_plan/`) | 구현된 부분 | 미구현 / 잔여 갭 |
| :--- | :--- | :--- | :--- |
| **뽀모도로 집중 모드** | [plan_first.md](plan_first.md), [korean-desk-companion-design.md](2026-07-27-korean-desk-companion-design.md), [pomodoro-tool-design.md](2026-08-01-pomodoro-tool-design.md) | [pomodoro_timer.py](../src/reachy_mini_conversation_app/tools/pomodoro_timer.py) 타이머·자동 휴식 전환·`task_status`/`task_cancel`·OpenAI 수면 중 완료 시 자동 기상 알림 구현 ([test_pomodoro.py](../tests/test_pomodoro.py)) | 1차 기획서의 **"집중 모드 시 안테나 다운 자세 연동"**은 미구현 (`pomodoro_timer.py`는 순수 `asyncio.sleep`만 수행). Gemini 로컬 스탠바이 중 타이머 완료 기상 연동도 미구현. |
| **일정 브리핑** | [first-submission-roadmap-design.md](2026-08-04-first-submission-roadmap-design.md) | 계획서 2차 백로그였던 **Google Calendar 정식 OAuth 2.0 + 기본 일정 폴백**을 [calendar_service.py](../src/reachy_mini_conversation_app/calendar_service.py) · [get_schedule.py](../src/reachy_mini_conversation_app/tools/get_schedule.py)로 선행 구현 | 1차 로드맵의 경량판(`daily_schedule` + 로컬 `.ics` / 비공개 ICS URL `icalendar` 파싱) 방식은 미구현(OAuth 방식으로 대체됨). |
| **로컬 웨이크워드 운영 안정화** | [wake-word-design.md](2026-10-27-wake-word-design.md#L7-L16) | `reachy_mini_v4.onnx` 기반 수면→`"리치미니"`→기상 E2E 동작 및 지연 로드/스테레오 평탄화/데드락 수정 완료 | ① **Gemini 웨이크 시 DoA 시선 미연동** (`_on_wake_detected`에 DoA 시선 없음, `GeminiRealtimeHandler`에 `sound_watcher` 속성 없음)<br>② **OpenAI 스탠바이의 로컬 웨이크 대체 미적용**<br>③ `WakeWordListener diag` INFO 로그 상시 출력 정리 미완<br>④ 얇은 임계값 마진(`0.9997`)·네이티브 세그폴트 근본 격리 미완 |
| **Gemini Live 백엔드 부가 기능** | [gemini-realtime-design.md](2026-10-23-gemini-realtime-design.md#L200-L211) | 핵심 음성·전사·끼어들기·도구·보이스·페르소나·재연결 완료 | ① **카메라 이미지 멀티모달 미전달** (`_sanitize_for_model`이 `b64_im`만 제거하고 Gemini에 이미지 Blob 미전송)<br>② **세션 resumption handle 미구현** (재연결 시 문맥 초기화)<br>③ **`config.py` fallback 보이스 함수**(`get_available_voices`/`get_default_voice`)에 `GEMINI_BACKEND` 분기 누락<br>④ **웹 UI `backend.config` RPC**가 Gemini를 미지원하고 무조건 `hf`로 덮어씀 |
| **문서 산출물 (재현·안전 설계)** | [korean-desk-companion-design.md](2026-07-27-korean-desk-companion-design.md), [first-submission-roadmap-design.md](2026-08-04-first-submission-roadmap-design.md) | `docs/oss_report/` 결과보고서·시나리오·발표자료, [SIM-ONBOARDING.md](../SIM-ONBOARDING.md), [README.md](../README.md) 구비 | 독립된 **안전 설계 문서**(토크 제한·충돌 대응 등) 미존재. `README.md` 상단에도 Gemini 백엔드·로컬 웨이크워드·비전(3D/YOLO)·DoA 최신 변경사항이 일부 미반영 상태. |

---

## 3. 미구현 (❌)

| 구분 | 계획 문서 (`oss_plan/`) | 미구현 내용 | 비고 |
| :--- | :--- | :--- | :--- |
| **착석 감지 + 부재 시 자동 슬립** | [plan_first.md](plan_first.md), [korean-desk-companion-design.md](2026-07-27-korean-desk-companion-design.md) | 카메라 기반 자율 착석 감지(사용자가 앉으면 자동 기상) 및 자리 비움 감지 기반 자동 슬립 | 현재는 음성 `detect_face` 도구(요청 시 1회 실행)와 단순 대화 무활동 타임아웃(`REACHY_MINI_APP_TIMEOUT_MINUTES`)만 존재 |
| **전용 커스텀 제스처·감정 안테나 모션** | [plan_first.md](plan_first.md), [CLAUDE.md](../CLAUDE.md#L48-L49) | 기지개 웨이크업 모션, 끄덕임, 감정별 전용 안테나 제어(기쁨·집중·수면) | SDK 기본 `wake_up()`/`goto_sleep()` 및 기존 `play_emotion`/`dance`만 재사용 중 |
| **사용자 표정·목소리 톤 기반 감정 인식** | [korean-desk-companion-design.md](2026-07-27-korean-desk-companion-design.md#L136) | 카메라 표정 분석 또는 음성 톤 분석으로 사용자 감정을 능동 추정해 반응 | 현재는 LLM이 대화 문맥으로 `play_emotion`을 호출하는 방식 |
| **물리 안전 장치 (안전 토크 홀드·충돌 감지)** | [plan_first.md](plan_first.md#L134-L135), [first-submission-roadmap-design.md](2026-08-04-first-submission-roadmap-design.md#L62-L63) | 수면 전환 시 토크 제한/홀드 제어 및 외력 충돌 감지 모듈(`safety/`) | 별도 안전 제어 모듈 없음 (`goto_sleep()` 및 종료 시 `sleep-on-exit`만 존재) |
| **DoA 고급 기능 (body yaw·카메라 융합)** | [doa-sound-gaze-design.md](2026-08-01-doa-sound-gaze-design.md#L77-L78) | ±70° 초과 시 `body_yaw` 연동 회전, DoA 감지 후 `head_tracking` 자동 인계 | 현재는 머리 yaw(±70°)만 회전하며 얼굴 추적과 자동 핸드오프 없음 |
| **웹 UI 백엔드 전환 토글 (OpenAI / Gemini)** | [openai-korean-voice-baseline-design.md](2026-08-01-openai-korean-voice-baseline-design.md#L115), [gemini-realtime-design.md](2026-10-23-gemini-realtime-design.md#L203-L206) | Settings UI에서 HF / OpenAI / Gemini 백엔드 선택·전환 | 현재 UI Connection 섹션은 HF(`deployed`/`local`)만 지원하며 OpenAI/Gemini는 `.env`로만 전환 |
| **Upstream PR 기여 / OROCA 튜토리얼** | [korean-desk-companion-design.md](2026-07-27-korean-desk-companion-design.md#L90-L95), [first-submission-roadmap-design.md](2026-08-04-first-submission-roadmap-design.md#L65-L66) | Pollen Robotics upstream에 웨이크 훅·로케일 확장 이슈/PR 제출 및 외부 커뮤니티 튜토리얼 | 코드베이스 내 증빙 링크/문서 확인 불가 (외부 GitHub 활동 항목) |

---

## 4. 참고: `oss_plan/` 계획에 없었으나 추가로 구현된 기능 (➕)

| 기능 | 구현 위치 | 설명 |
| :--- | :--- | :--- |
| **3D 안면 좌표 추정 & 시선 정렬 도구** | [face_detector_3d.py](../src/reachy_mini_conversation_app/vision/face_detector_3d.py), [detect_face.py](../src/reachy_mini_conversation_app/tools/detect_face.py) | IPD+얼굴폭 기반 핀홀 3D 거리/좌표 계산, `look_at_world_pose` 시선 정렬, 등록 사용자 호칭 응답 |
| **YOLOv8 실시간 사물 인식** | [yolo_detector.py](../src/reachy_mini_conversation_app/vision/yolo_detector.py), [detect_objects.py](../src/reachy_mini_conversation_app/tools/detect_objects.py) | COCO 80종 한국어 번역 사전 + 책상 위 사물 탐지/개수 요약 도구 |
| **다중 카메라 서비스 & 웹 UI 비전/캘린더 설정** | [camera_service.py](../src/reachy_mini_conversation_app/camera_service.py), [vision_config.py](../src/reachy_mini_conversation_app/vision_config.py), [console.py](../src/reachy_mini_conversation_app/console.py#L709-L896) | USB 웹캠/로봇/시뮬레이터 HUD 자동 전환, MJPEG 스트림, 웹 UI 카메라·얼굴 테스트·캘린더 OAuth 패널 |
| **커스텀 마이크 선택 & 소프트웨어 노이즈 게이트** | [audio_service.py](../src/reachy_mini_conversation_app/audio_service.py), [playback_pipeline.py](../src/reachy_mini_conversation_app/audio/playback_pipeline.py) | OS별 GStreamer 마이크 선택, 노이즈 게이트, GStreamer 1.28 playback segfault 회피 |
| **선언적 대화 시나리오 테스트 키트** | [run_scenarios.py](../scripts/run_scenarios.py), [scenario-testing.md](../docs/scenario-testing.md), `tests/scenarios/*.toml` | `offline` / `live` / `sim` 3종 타깃 자동 시나리오 검증 프레임워크 |
