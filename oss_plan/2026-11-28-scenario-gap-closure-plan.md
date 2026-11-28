# 시나리오 정의서(`docs/oss_report/시나리오.md`) 갭 마감 구현 계획

> **For agentic workers:** 태스크 단위로 구현하고 `[ ]` 체크박스로 추적한다. 각 태스크 완료 시 전체 게이트 통과 후 커밋한다.

**Goal:** [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md)에 명시되었으나 아직 미구현이거나 부분 구현 상태인 세부 동작(Gemini 웨이크 DoA 시선, 뽀모도로 안테나 자세·Gemini 자동 기상, 끄덕임/기상/감정 안테나 제스처, Gemini 멀티모달 카메라·설정 정합, 자율 착석 감지, 문서 정합화)을 단계별로 마감한다.

**Architecture:** 기존 백엔드 상속/분리 원칙(`huggingface_realtime.py` 무수정, `Move` 서브클래스 및 `Tool` 확장, 시뮬레이터/하드웨어 미지원 환경 폴백 보장)을 유지한다.

**Spec & References:**
- 시나리오 기준서: [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md)
- 현재 구현 현황: [`oss_plan/implementation_status.md`](implementation_status.md)
- 기구현 백필 기록: [`oss_plan/2026-11-28-implemented-features-backfill-plan.md`](2026-11-28-implemented-features-backfill-plan.md)

## Global Constraints

- `AGENTS.md` / `CLAUDE.md` 규칙 준수: `huggingface_realtime.py`·`conversation_handler.py` 불필요한 수정 금지, 도구는 예외 전파 대신 `{"error": ...}` 반환
- 튜닝 상수는 각 모듈 상단으로 집중, 실물 로봇 없이 MuJoCo 시뮬레이터에서도 동작해야 함(하드웨어 의존 기능은 mock/자가 비활성 경로 필수)
- 게이트: `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v`

---

### Task 1: Gemini 로컬 웨이크 시 DoA 시선 연동

**Goal:** Gemini 백엔드 + `WakeWordListener` 경로에서도 깨어난 직후 최근 발화 방향(DoA)을 바라보도록 맞춘다(현재는 `OpenAIRealtimeHandler.wake_from_standby`에만 존재).

**Files:**
- Modify: `src/reachy_mini_conversation_app/gemini_realtime.py` (`sound_watcher` 클래스 속성 추가, 필요 시 기상 시선 헬퍼)
- Modify: `src/reachy_mini_conversation_app/console.py` (`_on_wake_detected`의 `_do_wakeup`에서 `wake_up()` 직후 DoA 시선 큐잉)
- Modify: `src/reachy_mini_conversation_app/main.py` (`sound_watcher` 주입 대상이 `GeminiRealtimeHandler` 등 모든 핸들러 클래스에 일관 적용되는지 확인)
- Test: `tests/test_wake_glue.py`, `tests/test_sound_direction.py`

**Interfaces:**
- Consumes: `sound_direction.SoundDirectionWatcher.recent_speech_angle(WAKE_GAZE_MAX_AGE_S)`, `doa_angle_to_head_yaw()`, `queue_gaze()`
- Produces: `GeminiRealtimeHandler.sound_watcher: Any = None` (UI 핸들러 재빌드 시에도 유지되도록 클래스 속성)

**Steps:**
- [ ] 실패 테스트 작성: `tests/test_wake_glue.py`에 `_on_wake_detected` 실행 시 `sound_watcher.recent_speech_angle()` 값이 있으면 `queue_gaze`가 호출되고 `None`이면 건너뛰는 케이스 추가
- [ ] `gemini_realtime.py`: `GeminiRealtimeHandler` 클래스 속성으로 `sound_watcher: Any = None` 선언 (테스트와 `main.py` 주입 호환)
- [ ] `console.py`: `_on_wake_detected()` 내부 `_do_wakeup()`에서 `await asyncio.to_thread(self._robot.wake_up)` 이후, `sound_watcher`가 있으면 `recent_speech_angle(WAKE_GAZE_MAX_AGE_S)`를 조회해 `queue_gaze()` 호출(예외 시 경고 로그 후 계속 진행)
- [ ] 게이트 통과 및 커밋 (`feat: gaze toward wake caller on local wake-word wakeup`)

---

### Task 2: 뽀모도로 집중 안테나 자세·완료 알림 제스처 및 Gemini 로컬 스탠바이 자동 기상

**Goal:** [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md) 3단계의 "안테나 집중 자세 설정", "타이머 만료 시 스탠바이 자동 기상 + 안테나 흔들기 알림"을 OpenAI·Gemini 양쪽에서 완성한다.

**Files:**
- Modify: `src/reachy_mini_conversation_app/tools/pomodoro_timer.py` (집중 시작 시 안테나 다운/집중 포즈 `GotoQueueMove` 큐잉, 완료 시 알림용 안테나 제스처 큐잉 — 실패해도 타이머 동작은 계속)
- Modify: `src/reachy_mini_conversation_app/gemini_realtime.py` (`_handle_tool_result`에서 `_local_standby` 중 `go_to_sleep` 외 백그라운드 도구 완료/실패 시 깨우기 연동)
- Modify: `src/reachy_mini_conversation_app/console.py` (필요 시 `WakeWordListener` 중지 및 기상 모션 트리거 콜백 연결)
- Test: `tests/test_pomodoro.py`, `tests/test_gemini_realtime_tools.py`

**Interfaces:**
- Consumes: `deps.movement_manager`, `deps.reachy_mini`, `GotoQueueMove` (`dance_emotion_moves.py`)
- Produces: 집중 자세 안테나 각도 상수(모듈 상단), `GeminiRealtimeHandler`의 스탠바이 중 타이머 완료 기상 경로

**Steps:**
- [ ] 실패 테스트 작성:
  - `tests/test_pomodoro.py`: `phase="focus"` 시작 시 `movement_manager.queue_move`로 집중 안테나 자세가 큐잉되는지, 완료 시 알림 모션이 큐잉되는지 검증
  - `tests/test_gemini_realtime_tools.py`: `_local_standby=True` 상태에서 `pomodoro_timer` 완료 시 `wake_up` / `exit_local_standby` 경로가 트리거되는지 검증 (`go_to_sleep`은 제외)
- [ ] `pomodoro_timer.py` 상단에 집중/완료 안테나 튜닝 상수 정의 및 안전 가드(`try/except` 로그 후 타이머 유지) 구현
- [ ] `gemini_realtime.py` + `console.py`에서 로컬 스탠바이 중 백그라운드 도구 완료 시 `wake_listener.stop()` → 기상 모션 → 세션 재수립 후 알림 발화 가능하도록 연결
- [ ] 게이트 통과 및 커밋 (`feat: add pomodoro focus antenna pose and gemini standby wakeup`)

---

### Task 3: 브리핑 고개 끄덕임(Nodding) 및 감정별 전용 안테나/기상 제스처 보강

**Goal:** [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md) 1·2·4단계의 "기지개 켜듯 기상(안테나 쫑긋)", "브리핑/경청 중 고개 끄덕임(Nodding)", "기쁨/경청/집중 감정별 안테나 제스처"를 코드베이스의 `Move` / 프롬프트로 구현한다.

**Files:**
- Modify: `src/reachy_mini_conversation_app/dance_emotion_moves.py` (예: `NodQueueMove` 또는 안테나/고개 끄덕임·기지개 보조 `Move` 구현)
- Create or Modify: `src/reachy_mini_conversation_app/tools/` (예: `nod.py` 신규 도구 또는 `move_head.py`/`play_emotion.py` 확장 여부 설계 결정)
- Modify: `profiles/desk_companion_ko/profile.md` (일정 브리핑·경청·기쁨 반응 시 제스처 도구 호출 지침 보강)
- Test: `tests/test_moves.py`, `tests/tools/`

**Steps:**
- [ ] 끄덕임·안테나 흔들기 제스처를 신규 `Tool`로 노출할지 기존 `play_emotion`/`move_head`를 확장할지 인터페이스 확정
- [ ] 실패 테스트 작성: `evaluate(t)` 반환 형상(`head_pose` 4x4, `antennas` 2요소, `body_yaw` float) 및 duration 경계값 검증
- [ ] `dance_emotion_moves.py` 및 도구 구현 + `desk_companion_ko/profile.md` 반영
- [ ] 게이트 통과 및 커밋 (`feat: add nodding and desk companion antenna gestures`)

---

### Task 4: Gemini Live 잔여 갭 마감 및 운영 로그 정리

**Goal:** [`oss_plan/2026-10-23-gemini-realtime-design.md`](2026-10-23-gemini-realtime-design.md) 및 [`oss_plan/2026-10-27-wake-word-design.md`](2026-10-27-wake-word-design.md)에 "후속 PR / 개선 포인트"로 기록된 잔여 항목을 정리한다.

**Files:**
- Modify: `src/reachy_mini_conversation_app/gemini_realtime.py` (`camera` 도구의 `b64_im` JPEG bytes를 `send_realtime_input(media=...)` 또는 `send_client_content` 이미지 파트로 전달; 선택적으로 세션 resumption handle 지원 검토)
- Modify: `src/reachy_mini_conversation_app/config.py` (`get_available_voices()`, `get_default_voice()`에 `GEMINI_BACKEND` 분기 추가)
- Modify: `src/reachy_mini_conversation_app/console.py` (`backend.config` RPC가 Gemini 백엔드 상태를 의도치 않게 `hf`로 덮어쓰지 않도록 가드 또는 명확한 에러 반환)
- Modify: `src/reachy_mini_conversation_app/audio/wake_word.py` (`WakeWordListener diag` 주기 로그를 `DEBUG` 레벨로 조정)
- Test: `tests/test_gemini_realtime.py`, `tests/test_gemini_realtime_tools.py`, `tests/test_config.py`, `tests/test_console.py`

**Steps:**
- [ ] `config.py` fallback 보이스 함수의 `GEMINI_BACKEND` 분기 테스트 추가 및 구현
- [ ] `gemini_realtime.py` `camera` 도구 실행 결과의 `b64_im` 이미지를 Gemini Live 세션에 전달하는 경로 테스트 및 구현
- [ ] `console.py` `backend.config` RPC 가드 및 `wake_word.py` 진단 로그 레벨 조정
- [ ] 게이트 통과 및 커밋 (`fix: close gemini multimodal camera, voice fallback, and diag log gaps`)

---

### Task 5: 자율 착석 감지 & 부재 시 자동 슬립 (Phase 2 백로그)

**Goal:** [`docs/oss_report/시나리오.md`](../docs/oss_report/시나리오.md) 1단계("사용자가 책상에 앉으면 감지") 및 [`oss_plan/2026-07-27-korean-desk-companion-design.md`](2026-07-27-korean-desk-companion-design.md) 2차 백로그("착석 감지 + 부재 시 자동 슬립")를 자율 백그라운드 모듈로 구현한다.

**Files:**
- Create: `src/reachy_mini_conversation_app/vision/presence_watcher.py` (카메라/YOLO·얼굴 기반 착석·이석 상태 전이 감지기, 히스테리시스 N초 이상 유지 시 콜백, 시뮬/카메라 없음 환경 안전 폴백)
- Modify: `src/reachy_mini_conversation_app/config.py`, `.env.example` (opt-in 플래그 및 이석 타임아웃 상수/env 추가)
- Modify: `src/reachy_mini_conversation_app/main.py` (워처 시작/중지 및 스탠바이/수면 콜백 연결)
- Test: `tests/test_presence_watcher.py`

**Steps:**
- [ ] 착석 감지(스탠바이→기상 트리거 조건)와 부재 감지(이석 지속 시간→자동 슬립) 히스테리시스 스펙 확정
- [ ] 실패 테스트 작성: 프레임 히스테리시스(연속 감지/부재), 카메라 없음(`None`) 안전 폴백, 스탠바이/깨어남 상태별 중복 호출 방지
- [ ] `presence_watcher.py` + `config.py` + `main.py` 연동 구현
- [ ] 게이트 통과 및 커밋 (`feat: add autonomous seating and absence sleep watcher`)

---

### Task 6: 문서·설정 정합화 (`시나리오.md`, `README.md`, 안전 설계, 웨이크 문구)

**Goal:** 시나리오 정의서, 루트 `README.md`, `.env.example`, 코드 기본값 간 불일치를 해소한다.

**Files:**
- Modify: `README.md` (Gemini Live 백엔드, 로컬 `openWakeWord`, 3D 얼굴/YOLOv8 비전, DoA 시선, Google Calendar OAuth 최신 기능 반영)
- Modify: `docs/oss_report/시나리오.md` (현행 모델명·Google Calendar OAuth 반영 및 미완 항목 체크 상태 동기화)
- Modify: `src/reachy_mini_conversation_app/audio/wake_word.py` 또는 `.env.example` (`DEFAULT_WAKE_PHRASES`에 `"리치야"` 포함 여부 결정 및 일관화)
- Verify: `oss_plan/2026-08-04-first-submission-roadmap-design.md`의 **안전 설계 내용**(토크·슬립·오류 격리)을 `README.md`에 정리 (별도 `docs/` 마크다운 추가 금지 — `AGENTS.md` 준수)

**Steps:**
- [ ] `DEFAULT_WAKE_PHRASES` vs `.env.example` vs `시나리오.md` 호출어(`"리치야"`, `"리치미니"`) 일치화 여부 확인
- [ ] `README.md`에 Gemini/로컬 웨이크/비전/DoA/안전 설계 섹션 업데이트
- [ ] `docs/oss_report/시나리오.md` 모델명(`gpt-realtime-mini` / `gemini-3.8-live`) 및 캘린더 구현 상태(60% → 실제 반영 상태) 업데이트
- [ ] 게이트 통과 (`ruff`, `mypy`, `pytest`) 및 최종 커밋 (`docs: align README and scenario report with current codebase`)

---

## Verification

각 태스크 완료 및 전체 마감 후 아래 전체 게이트를 통과해야 한다.

```bash
ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v
```
