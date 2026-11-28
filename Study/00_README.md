# Reachy Mini Conversation App 코드베이스 스터디 가이드

[목차](00_README.md) | [다음: 01. 전체 시스템 아키텍처 →](01_architecture_overview.md)

---

## Top-down 학습 철학

이 스터디 문서는 **Pollen Robotics**의 `reachy_mini_conversation_app`을 베이스 프레임워크로 삼아 **한국어 스마트 데스크 동반자(DeskMate)** 기능을 확장한 전체 코드베이스를 **큰 그림(Top)에서 세부 구현(Down)으로** 순서대로 이해할 수 있도록 구성했습니다.

코드를 파일 단위로 무작정 읽는 대신, 아래 4단계 흐름으로 학습합니다.

```mermaid
flowchart LR
    S1["1단계: 큰 그림과 실행 흐름\n01 ~ 03"] --> S2["2단계: 실시간 AI · 인지 · 모션\n04 ~ 06"]
    S2 --> S3["3단계: 도구 · 비전 · 기억 · 페르소나\n07 ~ 09"]
    S3 --> S4["4단계: 웹 UI · 테스트 · 개발 워크플로\n10 ~ 11"]
```

---

## 전체 문서 목차

### 1단계: 큰 그림과 실행 흐름 (Top-Level & Runtime Loop)

| 순서 | 문서 | 핵심 주제 | 주요 대상 파일 |
| :---: | :--- | :--- | :--- |
| 01 | [01_architecture_overview.md](01_architecture_overview.md) | 전체 아키텍처, 4단계 시나리오 상태, 멀티스레드/asyncio 모델 | 전체 `src/` 구조, `CLAUDE.md`, `README.md` |
| 02 | [02_entrypoint_and_lifecycle.md](02_entrypoint_and_lifecycle.md) | CLI/앱 진입점, `.env` 설정 로딩, 원격 데몬 자동 기동, 슬립/종료 분기 | `main.py`, `config.py`, `utils.py`, `daemon_autostart.py`, `app_lifecycle.py`, `startup_settings.py` |
| 03 | [03_local_stream_and_audio.md](03_local_stream_and_audio.md) | `LocalStream` 3대 코루틴, GStreamer 마이크 선택, 노이즈 게이트, Barge-in | `console.py`, `streaming.py`, `audio_service.py`, `audio/playback_pipeline.py`, `audio/startup_config.py` |

### 2단계: 실시간 AI 백엔드, 깨우기, 모션 제어

| 순서 | 문서 | 핵심 주제 | 주요 대상 파일 |
| :---: | :--- | :--- | :--- |
| 04 | [04_realtime_backends.md](04_realtime_backends.md) | `ConversationHandler` 추상 계약 및 HF / OpenAI / Gemini 3종 백엔드 비교 | `conversation_handler.py`, `huggingface_realtime.py`, `openai_realtime.py`, `gemini_realtime.py` |
| 05 | [05_wake_word_and_doa.md](05_wake_word_and_doa.md) | 전사 대기 vs 로컬 ONNX 웨이크워드(`openWakeWord`), reSpeaker DoA 시선 제어 | `audio/wake_word.py`, `audio/wake_engines.py`, `sound_direction.py` |
| 06 | [06_motion_and_idle_policy.md](06_motion_and_idle_policy.md) | 60 Hz 단일 제어점 `MovementManager`, 호흡/춤/감정 블렌딩, 180초 유휴 정책 | `moves.py`, `dance_emotion_moves.py`, `idle_policy.py` |

### 3단계: 도구 확장, 비전/외부 연동, 페르소나

| 순서 | 문서 | 핵심 주제 | 주요 대상 파일 |
| :---: | :--- | :--- | :--- |
| 07 | [07_tools_and_mcp.md](07_tools_and_mcp.md) | `Tool` 레지스트리, `BackgroundToolManager`(뽀모도로), MCP Client & Tool Spaces | `tools/core_tools.py`, `tools/background_tool_manager.py`, `mcp_client.py`, `tool_spaces.py` |
| 08 | [08_vision_memory_calendar.md](08_vision_memory_calendar.md) | `CameraService`, 3D 안면 좌표 추정, YOLOv8 객체 인식, 장기 기억, 구글 캘린더 | `camera_service.py`, `vision/*`, `vision_config.py`, `memory.py`, `calendar_service.py` |
| 09 | [09_personalities_and_prompts.md](09_personalities_and_prompts.md) | `profile.md` 스키마 v1, 도구 오버라이드, 메모리-프롬프트 결합, 한국어 페르소나 | `profile_store.py`, `profile_toolsets.py`, `personality.py`, `prompts.py`, `avatars.py` |

### 4단계: 웹 UI 제어 계층 및 테스트/개발 워크플로

| 순서 | 문서 | 핵심 주제 | 주요 대상 파일 |
| :---: | :--- | :--- | :--- |
| 10 | [10_web_ui_and_rpc.md](10_web_ui_and_rpc.md) | FastAPI REST API, `/rpc` JSON-RPC over WebSocket, Vanilla JS SPA | `console.py`, `*_routes.py`, `tool_settings.py`, `static/index.html`, `static/js/*` |
| 11 | [11_testing_and_dev_workflow.md](11_testing_and_dev_workflow.md) | `pytest` 단위 테스트, 시나리오 TOML 러너, MuJoCo 시뮬, 품질 게이트 | `tests/`, `scripts/run_scenarios.py`, `run_sim_mujoco.ps1`, `pyproject.toml`, `AGENTS.md` |

---

## 코드베이스 디렉터리 트리 요약

```text
reachy_mini_conversation_app/
├── pyproject.toml                 # 패키지 메타데이터, 의존성, ruff/mypy 설정
├── .env.example                   # 환경변수 템플릿
├── run_sim_mujoco.ps1 / .sh       # MuJoCo 3D 시뮬레이션 + 웹 UI 원클릭 실행 스크립트
├── profiles/                      # 번들 페르소나 프로필 (예: default/, desk_companion_ko/)
├── scripts/                       # 시나리오 테스트 러너(run_scenarios.py), 스파이크/빌드 스크립트
├── tests/                         # src/를 미러링하는 pytest 단위·통합 테스트 및 scenarios/*.toml
├── Study/                         # 현재 스터디 문서 폴더
└── src/reachy_mini_conversation_app/
    ├── main.py                    # CLI(main) 및 ReachyMiniApp(ReachyMiniConversationApp) 진입점
    ├── config.py                  # Config 클래스, .env 로딩, 데몬 주소/백엔드 해석
    ├── utils.py                   # CLI 인자 파싱(parse_args), 로거 설정
    ├── daemon_autostart.py        # 원격 데몬 상태 조회 및 자동 기동
    ├── app_lifecycle.py           # 시작 시 기상(wake_up_if_sleeping), 종료 시 취침/앱 중지 요청
    ├── console.py                 # LocalStream (오디오 입출력 루프 + FastAPI/JSON-RPC 웹 서버)
    ├── streaming.py               # AsyncStreamHandler, AdditionalOutputs, PCM 변환/정규화
    ├── audio_service.py           # AudioDeviceService (GStreamer 마이크 선택, 노이즈 게이트)
    ├── sound_direction.py         # SoundDirectionWatcher (DoA 폴링), SpeakerGaze
    ├── conversation_handler.py    # ConversationHandler ABC (세 백엔드의 공통 인터페이스)
    ├── huggingface_realtime.py    # Hugging Face Realtime 백엔드 (OpenAI 호환 WS + 응답 직렬화)
    ├── openai_realtime.py         # OpenAI Realtime 백엔드 (24kHz 리샘플링 + STT 스탠바이)
    ├── gemini_realtime.py         # Gemini Live 백엔드 (google-genai + 로컬 웨이크워드 스탠바이)
    ├── moves.py                   # MovementManager (60Hz 제어 루프) & BreathingMove
    ├── dance_emotion_moves.py     # DanceQueueMove, EmotionQueueMove, GotoQueueMove
    ├── idle_policy.py             # 대화 비활성 180초 후 로컬 가중치 기반 유휴 행동 선택
    ├── camera_service.py          # CameraService (USB 웹캠 / 로봇 카메라 / 시뮬 POV 폴백)
    ├── vision_config.py           # VisionConfig (.vision_settings.json)
    ├── memory.py                  # 장기 기억(memory.v1.json) CRUD 및 프롬프트 포매팅
    ├── calendar_service.py        # GoogleCalendarService (OAuth 2.0 + 일정 조회/폴백)
    ├── profile_store.py           # profile.md 파싱/저장 (TOML front matter + Markdown)
    ├── profile_toolsets.py        # profile_toolsets.json 기반 프로필별 도구 오버라이드
    ├── personality.py             # 페르소나 목록/저장/삭제 및 사용 가능 도구 카탈로그
    ├── prompts.py                 # 메모리 + 프로필 지시문 + 보이스 + 인사말 조합
    ├── avatars.py                 # SVG 아바타 ID 및 마크업 해석
    ├── startup_settings.py        # startup_settings.json (UI에서 선택한 시작 프로필/보이스)
    ├── mcp_client.py              # Streamable HTTP 원격 MCP 클라이언트
    ├── tool_spaces.py             # HF Space MCP 도구 설치/제거/캐시 매니페스트 관리
    ├── tool_settings.py           # 도구 변경 시 레지스트리 재로딩 및 세션 재시작 조정
    ├── *_routes.py                # personality_routes, profile_tool_routes, tool_space_routes
    ├── audio/                     # wake_word.py, wake_engines.py, playback_pipeline.py, startup_config.py
    ├── vision/                    # face_detector_3d.py, yolo_detector.py
    ├── tools/                     # core_tools.py, background_tool_manager.py, 개별 Tool 구현체
    └── static/                    # Vanilla JS ES Modules SPA (index.html, style.css, js/)
```

---

## 빠른 실행 & 품질 게이트 치트시트

- **웹 UI 포함 실행**: `reachy-mini-conversation-app --ui` (`http://127.0.0.1:7860/`)
- **특정 프로필 지정 실행**: `reachy-mini-conversation-app --ui --profile desk_companion_ko`
- **MuJoCo 3D 시뮬레이터 원클릭 실행 (Windows PowerShell)**: `./run_sim_mujoco.ps1`
- **MuJoCo 3D 시뮬레이터 실행 (macOS / Linux)**: `./run_sim_mujoco.sh`
- **오프라인 시나리오 테스트**: `python scripts/run_scenarios.py --target offline`
- **전체 코드 품질 게이트 (PR 전 필수)**:
  ```bash
  ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v
  ```
