[← 목차](00_README.md) | [목차](00_README.md) | [다음: 02. 진입점, 설정 및 수명주기 →](02_entrypoint_and_lifecycle.md)

# 01. 전체 시스템 아키텍처 한눈에 보기

## 이 문서에서 배우는 것
- 이 프로젝트가 **Pollen Robotics upstream** 위에서 어떻게 **한국어 데스크 동반자(DeskMate)**로 확장되었는지 이해한다.
- 앱 전체의 **4단계 사용자 시나리오 상태 흐름**을 파악한다.
- 오디오, AI 백엔드, 도구, 모션, 비전, 웹 UI가 서로 연결되는 **전체 컴포넌트 구조**를 이해한다.
- 앱 내부에서 동시에 돌아가는 **스레드와 `asyncio` 태스크 모델**을 한눈에 정리한다.

---

## 핵심 개념 & 큰 그림

### 1. 프로젝트 정체성과 설계 원칙
이 저장소는 [`reachy_mini`](https://github.com/pollen-robotics/reachy_mini) SDK 위에서 동작하는 대화형 로봇 애플리케이션입니다.
- **Upstream 기반**: 실시간 음성 파이프라인, `MovementManager` 모션 큐, `Tool` 프레임워크, 페르소나(`profiles/`) 시스템, MCP Tool Spaces, 웹 UI를 제공합니다.
- **DeskMate Fork 확장**:
  - **OpenAI Realtime(`openai_realtime.py`)** 및 **Gemini Live(`gemini_realtime.py`)** 백엔드 추가
  - **한국어 데스크 동반자 페르소나** (`profiles/desk_companion_ko/profile.md`)
  - **슬립 대기 ↔ 웨이크 루프** (OpenAI 전사 기반 스탠바이 + Gemini 로컬 `openWakeWord` 음향 웨이크워드)
  - **reSpeaker 음원 방향(DoA) 추적 시선 제어** (`sound_direction.py`)
  - **3D 안면 인식(`Face3DDetector`), YOLOv8 객체 인식(`YOLODetector`), Google Calendar 연동, 뽀모도로 타이머**

> [!NOTE]
> `AGENTS.md` 및 `CLAUDE.md`에 따라, upstream 핵심 파일(`huggingface_realtime.py` 등)의 수정은 최소화하고 서브클래스(`OpenAIRealtimeHandler`)나 독립 핸들러(`GeminiRealtimeHandler`), 개별 `Tool` 파일로 기능을 분리해 유지보수 충돌을 피합니다.

---

### 2. 핵심 4단계 시나리오 상태 흐름

```mermaid
stateDiagram-v2
    [*] --> Awake : "앱 시작 (wake_up_if_sleeping)"
    Awake --> DeskPartner : "초기 인사 및 대화 시작"
    DeskPartner --> DeskPartner : "도구 호출 (일정·뽀모도로·날씨·비전·모션)"
    DeskPartner --> Standby : "go_to_sleep 도구 호출 / 무활동 타임아웃"
    Standby --> Awake : "웨이크 워드 감지 (전사 또는 openWakeWord)"
    DeskPartner --> Shutdown : "Ctrl+C / 대시보드 중지"
    Standby --> Shutdown : "Ctrl+C / 대시보드 중지"
    Shutdown --> [*] : "리소스 정리 (Ctrl+C 시 취침 모션)"
```

---

### 3. 전체 컴포넌트 아키텍처

```mermaid
flowchart TD
    User["사용자 (음성 / 카메라 / 웹 브라우저)"] -->|마이크 입력| AudioIn["AudioDeviceService / robot.media"]
    User <-->|"HTTP + WebSocket /rpc"| WebUI["FastAPI + Vanilla JS SPA (:7860)"]

    AudioIn --> LocalStream["LocalStream (console.py)\nrecord_loop / play_loop / startup_loop"]
    WebUI <--> LocalStream

    LocalStream -->|"16kHz raw PCM"| Wake["WakeWordListener\n(audio/wake_word.py)"]
    Wake -->|"웨이크 감지 -> 기상"| LocalStream

    LocalStream <-->|"audio frames + AdditionalOutputs"| Handler["ConversationHandler\n(HF / OpenAI / Gemini)"]
    Handler <-->|"WebSocket / Live API"| CloudLLM["실시간 멀티모달 AI\n(HF / OpenAI / Gemini)"]

    Handler -->|"도구 실행 요청"| BTM["BackgroundToolManager\n(비동기 백그라운드 오케스트레이터)"]
    BTM --> Tools["Tool 레지스트리 (core_tools.py)\n내장 도구 / 외부 도구 / MCP Tool Spaces"]

    Tools -->|"모션 큐 적재"| MoveMgr["MovementManager (moves.py)\n60 Hz 단일 제어 루프"]
    DoA["SoundDirectionWatcher\n(sound_direction.py)"] -->|"DoA 화자 시선"| MoveMgr
    Handler -->|"speaking/listening 상태"| MoveMgr

    Tools --> Vision["CameraService + Face3DDetector + YOLODetector"]
    Tools --> Memory["memory.py (memory.v1.json)"]
    Tools --> Calendar["GoogleCalendarService (calendar_service.py)"]

    MoveMgr -->|"robot.set_target()"| SDK["ReachyMini SDK / Daemon (:8000)\n(실물 로봇 또는 MuJoCo 시뮬레이터)"]
    LocalStream -->|"push_audio_sample()"| SDK
```

---

## 관련 파일 및 주요 심볼 맵

| 계층 | 파일 경로 | 핵심 클래스 / 함수 | 역할 |
| :--- | :--- | :--- | :--- |
| 진입/설정 | `main.py`, `config.py` | `main()`, `run()`, `Config` | CLI/대시보드 앱 초기화, 설정 로딩, 컴포넌트 조립 |
| 스트림/UI | `console.py`, `streaming.py` | `LocalStream`, `AdditionalOutputs` | 오디오 입출력 루프, 백엔드 수명주기 관리, FastAPI & `/rpc` 서버 |
| AI 백엔드 | `conversation_handler.py`, `*_realtime.py` | `ConversationHandler`, `HuggingFaceRealtimeHandler`, `OpenAIRealtimeHandler`, `GeminiRealtimeHandler` | 실시간 음성/텍스트/도구 호출 세션 관리 |
| 모션 제어 | `moves.py`, `dance_emotion_moves.py`, `idle_policy.py` | `MovementManager`, `BreathingMove`, `GotoQueueMove`, `choose_idle_tool_call()` | 60 Hz 모터 제어, 포즈 보간, 유휴 행동 선택 |
| 깨우기/DoA | `audio/wake_word.py`, `audio/wake_engines.py`, `sound_direction.py` | `WakeWordListener`, `OpenWakeWordEngine`, `SoundDirectionWatcher`, `SpeakerGaze` | 슬립 대기 웨이크워드 감지 및 음원 방향 주시 |
| 도구/MCP | `tools/core_tools.py`, `tools/background_tool_manager.py`, `mcp_client.py`, `tool_spaces.py` | `Tool`, `ToolDependencies`, `BackgroundToolManager`, `RemoteMcpToolClient` | LLM Function Calling, 비동기 장기 작업, HF Space MCP 연동 |
| 인지/데이터 | `camera_service.py`, `vision/*`, `memory.py`, `calendar_service.py` | `CameraService`, `Face3DDetector`, `YOLODetector`, `GoogleCalendarService` | 영상 획득, 3D 얼굴/객체 인식, 장기 기억, 캘린더 일정 |
| 페르소나 | `profile_store.py`, `profile_toolsets.py`, `personality.py`, `prompts.py` | `ProfileDefinition`, `get_session_instructions()` | 프로필 파싱, 도구 필터링, 시스템 프롬프트 조립 |

---

## 동시성 & 스레드/비동기 실행 모델

앱을 읽을 때 가장 중요한 점은 **어떤 코드가 `asyncio` 이벤트 루프에서 돌고, 어떤 코드가 별도 OS 스레드에서 도는지** 구분하는 것입니다.

| 실행 주체 | 종류 | 주기 / 역할 | 이벤트 루프와의 통신 방식 |
| :--- | :--- | :--- | :--- |
| **메인 스레드 (`LocalStream.launch`)** | `asyncio.run(runner())` | `_run_handler_startup_loop`, `record_loop`, `play_loop`, 백엔드 수신/송신 태스크, `BackgroundToolManager` | 기준 이벤트 루프(`self._asyncio_loop`) |
| **`MovementManager.working_loop`** | Daemon Thread | `60 Hz` (`1/60s`)로 `robot.set_target()` 호출 | 스레드 안전한 `queue.Queue` (`_command_queue`)로 명령 수신 |
| **`WakeWordListener._worker_loop`** | Daemon Thread | `feed()`로 받은 PCM을 `16 kHz` `1280`샘플(80ms) 단위로 ONNX 추론 | 감지 시 `loop.call_soon_threadsafe(self._on_wake, phrase)` |
| **`SoundDirectionWatcher`** | Daemon Thread | `0.4s`마다 `/api/state/doa` HTTP GET 폴링 | 콜백에서 `MovementManager.queue_move()` 호출 |
| **Uvicorn UI 서버 (`--ui`)** | Daemon Thread | `0.0.0.0:7860` FastAPI + WebSocket `/rpc` 요청 처리 | `asyncio.run_coroutine_threadsafe(..., get_loop())`로 제어 위임 |
| **Inactivity Timeout 감시** | Daemon Thread | `1.0s`마다 `seconds_since_activity()` 확인 후 타임아웃 시 취침 실행 | `asyncio.run(GoToSleep()(deps))` 또는 `stream_manager.close()` |
| **Stop Event 폴링** | Daemon Thread | 대시보드 앱 종료 시그널(`app_stop_event.wait()`) 대기 | `stream_manager.close()` → `loop.call_soon_threadsafe` |

---

## Upstream 코드 vs Fork 확장 경계

- **Upstream 유지 코어**: `huggingface_realtime.py`, `conversation_handler.py`, `moves.py`, `tools/core_tools.py`, `tools/background_tool_manager.py`, `tool_spaces.py`, `mcp_client.py`, `profile_store.py` 등.
- **OpenAI 확장 (`openai_realtime.py`)**: `HuggingFaceRealtimeHandler`를 상속해 `24 kHz` 리샘플링(`resample_pcm`)과 전사 전용 슬립 대기(`enter_standby` / `wake_from_standby`)를 추가했습니다.
- **Gemini 확장 (`gemini_realtime.py`)**: 프로토콜이 완전히 달라 `ConversationHandler`를 직접 구현하고, `WakeWordListener`와 연동되는 로컬 슬립 대기(`enter_local_standby` / `exit_local_standby`)를 제공합니다.
- **공모전(DeskMate) 전용 도구/서비스**: `sound_direction.py`, `vision/`, `camera_service.py`, `calendar_service.py`, `tools/detect_face.py`, `tools/detect_objects.py`, `tools/get_schedule.py`, `tools/pomodoro_timer.py`, `profiles/desk_companion_ko/`.

---

## 핵심 포인트 / 주의사항
1. **단일 로봇 제어점 원칙**: 로봇 모터를 직접 제어하는 `robot.set_target()` 호출은 `MovementManager.working_loop` 스레드 한 곳에서만 일어납니다(단, `wake_up`/`goto_sleep` 같은 SDK 매크로 모션 전후에는 `movement_manager.stop()`으로 충돌을 방지합니다).
2. **도구 예외 격리**: LLM이 호출하는 도구는 실패하더라도 예외를 루프로 던지지 않고 `{"error": ...}` 딕셔너리를 반환해 실시간 음성 대화가 끊기지 않게 설계되어 있습니다.
3. **시뮬레이터 호환성**: DoA(`DOA_FAILURE_LIMIT=10`)나 카메라(`_generate_simulated_frame`)처럼 실물 하드웨어가 없을 때도 앱이 죽지 않고 우아하게 폴백하도록 구현되어 있습니다.

---

## 학습 체크포인트
1. 왜 `MovementManager`는 `asyncio` 코루틴이 아닌 별도의 60 Hz 스레드로 분리되어 있고, 외부 스레드에서는 `_command_queue`를 통해서만 통신할까요?
2. `OpenAIRealtimeHandler`는 `HuggingFaceRealtimeHandler`를 상속하지만, `GeminiRealtimeHandler`는 `ConversationHandler`를 직접 구현한 이유는 무엇일까요?
3. 웹 UI(`/rpc`) 스레드에서 활성 대화 세션을 재시작하거나 성격을 바꿀 때 왜 `asyncio.run_coroutine_threadsafe`가 필요할까요?

[← 목차](00_README.md) | [목차](00_README.md) | [다음: 02. 진입점, 설정 및 수명주기 →](02_entrypoint_and_lifecycle.md)
