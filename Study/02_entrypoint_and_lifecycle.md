[← 01. 전체 시스템 아키텍처](01_architecture_overview.md) | [목차](00_README.md) | [다음: 03. 오디오 파이프라인과 LocalStream →](03_local_stream_and_audio.md)

# 02. 진입점, 설정 로딩, 데몬 연결 및 수명주기

## 이 문서에서 배우는 것
- 콘솔 CLI 실행과 Reachy Mini 대시보드 앱 실행이라는 **두 가지 진입점**의 차이를 이해한다.
- `Config`가 `.env`, `startup_settings.json`, `LOCKED_PROFILE`, CLI `--profile`을 어떤 순서로 해석하는지 파악한다.
- 원격 데몬 자동 기동(`daemon_autostart.py`)과 시작 시 자동 기상(`wake_up_if_sleeping`) 절차를 따라간다.
- 음성 종료(`go_to_sleep_action`)의 **3가지 라우팅 우선순위**와 `Ctrl+C` vs 대시보드 중지 시의 종료 동작 차이를 이해한다.

---

## 핵심 개념 & 큰 그림

### 앱 시작부터 메인 루프 진입까지

```mermaid
sequenceDiagram
    participant Entry as "main.py (main / ReachyMiniConversationApp)"
    participant Cfg as "config.py & startup_settings.py"
    participant Daemon as "daemon_autostart.py & ReachyMini"
    participant Life as "app_lifecycle.py"
    participant Stream as "LocalStream (console.py)"

    Entry->>Cfg: "1. parse_args(), set_instance_path(), .env & startup_settings 로드"
    Entry->>Cfg: "2. 백엔드별 필수 API 키 검증 (OpenAI / Gemini)"
    Entry->>Daemon: "3. resolve_daemon_connection() -> 원격이면 ensure_remote_daemon_running()"
    Daemon-->>Entry: "4. ReachyMini(**robot_kwargs) 연결 (fresh start면 최대 4회 재시도)"
    Entry->>Life: "5. wake_up_if_sleeping(robot) — SLEEP_HEAD_POSE 거리 검사 후 기상"
    Entry->>Stream: "6. MovementManager, ToolDependencies, Handler, LocalStream 생성"
    Entry->>Stream: "7. UI 서버(--ui), initialize_tools(), movement_manager.start(), wobbling 활성화"
    Entry->>Stream: "8. stream_manager.launch() 블로킹 실행"
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `main.py` | `main()`, `run()`, `ReachyMiniConversationApp` | CLI/앱 진입점, 의존성 조립, 타임아웃/종료 시그널 처리 |
| `utils.py` | `parse_args()`, `setup_logger()` | `--no-camera`, `--ui`, `--debug`, `--robot-name`, `--profile`, `tool-spaces` CLI 파싱 |
| `config.py` | `Config`, `config`, `resolve_daemon_connection()`, `get_conversation_backend()` | `.env` 로드, 백엔드/보이스/데몬/프로필 경로 해석 |
| `daemon_autostart.py` | `get_daemon_state()`, `ensure_remote_daemon_running()` | 원격 데몬 상태 폴링 및 opt-in 자동 시작 |
| `app_lifecycle.py` | `wake_up_if_sleeping()`, `request_stop_current_app()`, `run_go_to_sleep_tool()` | 수면 포즈 판별, 시작 시 기상, 데몬 앱 중지 HTTP 요청 |
| `startup_settings.py` | `read_startup_settings()`, `write_startup_settings()`, `load_startup_settings_into_runtime()` | UI에서 선택한 시작 프로필·보이스를 `startup_settings.json`에 저장/복원 |

---

## 동작 흐름 상세 해설

### 1. 두 가지 진입점 (`main.py`)
1. **CLI 모드 (`main()`)**: `pyproject.toml`의 `reachy-mini-conversation-app` 스크립트 진입점입니다.
   - `args.command == "tool-spaces"`이면 앱을 띄우지 않고 `tool_spaces.handle_tool_spaces_command(args)`만 실행하고 종료합니다.
   - 그 외에는 `run(args)`를 호출합니다.
2. **대시보드 앱 모드 (`ReachyMiniConversationApp`)**: `reachy_mini_apps` entry-point로 등록되어 있으며, 데몬 대시보드가 이미 생성한 `reachy_mini` 인스턴스, `stop_event`, `settings_app`(FastAPI), `instance_path`를 받아 `run()`에 넘깁니다.
   - 참고: `main.py` 하단 `if __name__ == "__main__":`은 `ReachyMiniConversationApp().wrapped_run()`을 직접 실행할 때 사용됩니다.

### 2. 설정 로딩 우선순위 및 주요 환경변수 (`config.py`)
모듈 import 시점에 `find_dotenv(usecwd=True)`로 `.env`를 찾아 로드한 뒤 `config = Config()` 싱글톤을 생성합니다(`REACHY_MINI_SKIP_DOTENV=1`이면 건너뜀). 이후 `run()`에서 `instance_path`가 주어지면 `instance_path/.env`와 `startup_settings.json`을 덮어쓰고, CLI `--profile` 인자가 있으면 최우선으로 반영합니다. 단, `config.py` 상단의 `LOCKED_PROFILE`이 `None`이 아니면 모든 프로필 전환이 무시됩니다.

| 환경변수 | 기본값 | 설명 |
| :--- | :--- | :--- |
| `CONVERSATION_BACKEND` | `hf` | 대화 백엔드 (`hf`/`huggingface`, `openai`, `gemini`) |
| `OPENAI_API_KEY` / `OPENAI_REALTIME_MODEL` / `OPENAI_VOICE` | `-` / `gpt-realtime-mini` / `marin` | OpenAI Realtime 설정 |
| `GEMINI_API_KEY` / `GEMINI_LIVE_MODEL` / `GEMINI_VOICE` | `-` / `gemini-3.8-live` / `Kore` | Gemini Live 설정 |
| `HF_REALTIME_CONNECTION_MODE` / `HF_REALTIME_WS_URL` / `HF_TOKEN` | `deployed` / `-` / `-` | Hugging Face 프록시 또는 직접 WebSocket 접속 |
| `REALTIME_TRANSCRIPTION_LANGUAGE` | `ko` | 음성 전사 언어 코드 |
| `REACHY_MINI_HOST` / `REACHY_MINI_PORT` | `(SDK auto)` / `8000` | `sim`/`localhost`/`127.0.0.1`은 `localhost_only`, IP는 `network` 모드 |
| `REACHY_MINI_AUTO_START_DAEMON` | `0` (`False`) | `1`이면 원격 데몬이 `stopped` 상태일 때 자동 시작 |
| `REACHY_MINI_SLEEP_ON_EXIT` | `1` (`True`) | `Ctrl+C` / `SIGBREAK` 종료 시 취침 모션 수행 여부 |
| `REACHY_MINI_STANDBY_ON_SLEEP` | `1` (`True`) | `go_to_sleep` 시 앱 종료 대신 슬립 대기 전환 여부 |
| `REACHY_MINI_WAKE_WORD_ENABLED` / `REACHY_MINI_WAKE_ENGINE` | `0` / `openwakeword` | 로컬 음향 웨이크워드 활성화 및 엔진 선택(`openwakeword`/`mock`) |
| `REACHY_MINI_WAKE_PHRASES` | `깨어나,리치미니,일어나` | OpenAI 전사 기반 웨이크 문구 목록 |
| `REACHY_MINI_DOA_LOOK` | `1` (`True`) | reSpeaker 음원 방향 추적 시선 제어 활성화 |
| `REACHY_MINI_APP_TIMEOUT_MINUTES` | `1440.0` (24시간) | 무활동 시 자동 수면 진입 시간 (`0` 이하로 비활성화) |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | `-` | 웹 UI Google Calendar OAuth 2.0 클라이언트 정보 |

### 3. 데몬 연결, 자동 기동, 시작 시 기상 (`daemon_autostart.py`, `app_lifecycle.py`)
- **원격 데몬 자동 기동**: `connection_mode == "network"`일 때 `ensure_remote_daemon_running()`이 `GET /api/daemon/status`를 확인합니다. 상태가 `"stopped"`이고 `REACHY_MINI_AUTO_START_DAEMON=1`이면 `POST /api/daemon/start?wake_up=false`를 호출한 뒤, `DEFAULT_START_TIMEOUT_S = 45.0`초 동안 `2.0`초 간격으로 `"running"`이 될 때까지 기다립니다.
- **미디어 준비 재시도**: 방금 데몬을 시작한 경우(`"started"`), 데몬의 미디어 프로듀서 등록 지연 때문에 `ReachyMini(**robot_kwargs)` 연결을 최대 `4`회(`5.0`초 간격) 재시도합니다.
- **시작 시 자동 기상**: `wake_up_if_sleeping(robot, logger)`가 `robot.get_current_head_pose()`와 SDK의 `SLEEP_HEAD_POSE` 간 거리를 계산합니다. 평행이동 `<= 0.05 m`이고 회전 `<= 0.35 rad`이면 수면 상태로 판단해 `robot.enable_motors()` + `robot.wake_up()`을 실행합니다.

### 4. `go_to_sleep_action()`의 3단계 라우팅 (`main.py`)
음성 명령이나 무활동 타임아웃으로 `deps.go_to_sleep`이 호출되면 다음 우선순위로 분기합니다.

```mermaid
flowchart TD
    Call["go_to_sleep 도구 호출 / 타임아웃"] --> P1{"Path 1: wake_listener 존재\nAND handler.request_local_standby?"}
    P1 -- 예 --> LocalStandby["1. wobbling 중지, MovementManager.stop()\n2. robot.goto_sleep()\n3. handler.request_local_standby() (Gemini 세션 종료)\n4. wake_listener.start()"]
    P1 -- 아니오 --> P2{"Path 2: STANDBY_ON_SLEEP=1\nAND handler.request_standby?"}
    P2 -- 예 --> OpenAIStandby["handler.request_standby()\n(취침 포즈 + 전사 전용 세션 유지)"]
    P2 -- 아니오 --> P3["Path 3 (레거시): go_to_sleep_and_stop_app()"]
    P3 --> Legacy["wobbling 중지 -> goto_sleep()\n-> POST /api/apps/stop-current-app\n-> stream_manager.close()"]
```

### 5. 종료 시그널 및 안전 정리 (`main.py`)
- Windows에서는 `signal.SIGBREAK`(콘솔 창 닫기 / `Ctrl+Break`)도 `KeyboardInterrupt`를 발생시켜 `Ctrl+C`와 동일한 경로를 타도록 연결합니다.
- `finally:` 블록에서 **콘솔 직접 종료(`keyboard_interrupted=True`)이고 `REACHY_MINI_SLEEP_ON_EXIT=1`이며 이미 취침 중(`in_standby` 또는 `go_to_sleep_requested`)이 아닌 경우**에만 `run_go_to_sleep_tool()`을 실행합니다.
- 반대로 대시보드/모바일에서 `app_stop_event`로 중지한 경우(`poll_stop_event`)에는 로봇을 재우지 않고 앱만 종료해 데몬이 로봇을 중립 자세로 되돌리도록 합니다.
- 마지막으로 `sound_watcher.stop()`, `own_ui_server.should_exit = True`, `movement_manager.stop(reset_to_neutral=False)`, `robot.disable_wobbling()`, `robot.media.close()`, `robot.client.disconnect()` 순서로 안전하게 정리합니다.

---

## 핵심 포인트 / 주의사항
- **인스턴스별 `.env` 오버라이드**: 대시보드에서 실행될 때는 `instance_path/.env`가 작업 디렉터리의 `.env`를 덮어씁니다. 설정 변경이 안 먹힐 때는 어느 `.env`가 로드되었는지 로그(`Loaded instance configuration from ...`)를 확인하세요.
- **고아 스탠바이 방지**: `REACHY_MINI_HOST=sim`으로 지정하면 `resolve_daemon_connection`이 `connection_mode="localhost_only"`를 강제해 같은 Wi-Fi의 실물 로봇에 잘못 연결되는 사고를 막아줍니다.
- **무활동 타임아웃의 기본값**: `DEFAULT_APP_TIMEOUT_MINUTES`는 `1440.0`(24시간)입니다. 장시간 테스트나 무인 대기 시에는 이 값을 조절하거나 `0`으로 꺼야 합니다.

---

## 학습 체크포인트
1. `REACHY_MINI_HOST`에 `"sim"`을 넣었을 때와 `"192.168.0.144"`를 넣었을 때 `daemon_autostart.py`의 동작 여부가 어떻게 달라질까요?
2. 대시보드에서 앱을 중지할 때(`app_stop_event`)와 콘솔에서 `Ctrl+C`를 누를 때 로봇의 최종 자세(깨어 있음 vs 잠듦)가 다른 이유는 무엇인가요?
3. `go_to_sleep_action()`에서 Gemini + `WakeWordListener` 조합이 OpenAI `request_standby`보다 먼저 검사되는 이유는 무엇일까요?

[← 01. 전체 시스템 아키텍처](01_architecture_overview.md) | [목차](00_README.md) | [다음: 03. 오디오 파이프라인과 LocalStream →](03_local_stream_and_audio.md)
