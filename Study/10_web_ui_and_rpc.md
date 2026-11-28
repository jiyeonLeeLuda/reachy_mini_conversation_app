[← 09. 페르소나 프로필과 프롬프트 조합](09_personalities_and_prompts.md) | [목차](00_README.md) | [다음: 11. 테스트, 시뮬레이션 및 개발 워크플로 →](11_testing_and_dev_workflow.md)

# 10. 웹 UI, FastAPI REST API 및 JSON-RPC 제어 계층

## 이 문서에서 배우는 것
- 로컬 브라우저 UI와 원격 클라이언트(WebRTC DataChannel 등)가 공유하는 **`/rpc` JSON-RPC over WebSocket** 제어 표면을 이해한다.
- FastAPI REST 엔드포인트(`/api/audio/*`, `/api/camera/*`, `/api/vision/*`, `/api/calendar/*`)의 역할을 파악한다.
- 빌드 도구가 없는 **Vanilla JS ES Modules SPA** (`static/`)의 라우팅·상태 구독·오브(Orb) 구조를 살펴본다.
- FastAPI/RPC 워커와 `LocalStream` 메인 `asyncio` 루프 간의 스레드 경계 처리 패턴을 이해한다.

---

## 핵심 개념 & 큰 그림

### 백엔드 제어 표면과 프런트엔드 SPA 연결 구조

```mermaid
flowchart LR
    subgraph Browser["웹 브라우저 SPA (static/index.html + js/)"]
        Router["router.js (#/, #/personalities, #/tools, #/settings)"]
        Views["views/: talk.js | home.js | tools.js | settings.js"]
        ApiJS["api.js (WebSocket /rpc + fetch /api/*)"]
        Router --> Views --> ApiJS
    end

    subgraph Server["FastAPI + Uvicorn (:7860, console.py)"]
        RPC["JsonRpcServer (/rpc)\nconversation.* / backend.config\npersonalities.* / voices.*\nprofile_tools.* / tool_spaces.*"]
        REST["FastAPI REST API\n/api/audio/* | /api/camera/*\n/api/vision/* | /api/calendar/*"]
    end

    ApiJS <-->|"JSON-RPC 요청 + 실시간 푸시 알림"| RPC
    ApiJS <-->|"HTTP GET/POST + MJPEG 스트림"| REST
    RPC -->|"run_coroutine_threadsafe"| Loop["LocalStream asyncio 루프\n(핸들러 재시작 · 보이스/프로필 적용)"]
    Loop -->|"broadcast_threadsafe"| RPC
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `console.py` | `_init_settings_ui_if_needed()`, `_detach_framework_root_routes()`, `_dispatch_activity()`, `_emit_level()` | FastAPI 라우트·`/rpc` 마운트, 프레임워크 기본 라우트 제거, 실시간 이벤트 브로드캐스트 |
| `personality_routes.py` | `PersonalityOps`, `register_personality_methods()` | `personalities.*` / `voices.*` JSON-RPC 메서드 등록 및 스레드 안전 실행 |
| `profile_tool_routes.py` | `register_profile_tool_methods()` | `profile_tools.get` / `save` / `reset` JSON-RPC 메서드 등록 |
| `tool_space_routes.py` | `register_tool_space_methods()` | `tool_spaces.list` / `add` / `remove` JSON-RPC 메서드 등록 |
| `tool_settings.py` | `apply_tool_change()`, `raise_tool_settings_error()` | 도구 변경 후 `initialize_tools(force=True)` 및 세션 재시작 예약 |
| `static/js/main.js`, `router.js`, `api.js` | `boot()`, `createRouter()`, `rpcCall()`, `subscribe()`, `untilReady()` | SPA 부트스트랩, 해시 라우팅, 자동 재연결 WebSocket RPC 클라이언트 |
| `static/js/views/*.js` | `mountTalkView`, `mountHomeView`, `mountToolsView`, `mountSettingsView` | 대화 오브, 페르소나 카드, 도구/Space 관리, 설정 화면 |

---

## 동작 흐름 상세 해설

### 1. JSON-RPC 제어 계층 (`/rpc`)
Reachy Mini SDK의 `JsonRpcServer`를 FastAPI 앱에 마운트해 로컬 브라우저와 원격 WebRTC DataChannel 클라이언트가 **단일 프로토콜**로 앱을 제어합니다.

| 네임스페이스 | 메서드 | 동작 |
| :--- | :--- | :--- |
| `conversation` | `status`, `say`, `interrupt`, `mic` | 연결 상태 조회, 텍스트 발화 주입, 재생 큐 즉시 중단(Barge-in), 마이크 음소거 토글 |
| `backend` | `config` | Hugging Face 모드(`deployed`/`local`, 호스트/포트) 저장 및 백엔드 재시작 |
| `personalities` | `list`, `all`, `load`, `avatar`, `save`, `delete`, `apply` | 페르소나 목록/상세/아바타 조회, 커스텀 프로필 생성·수정·삭제·적용 |
| `voices` | `list`, `current`, `apply` | 활성 백엔드 보이스 목록/현재 보이스 조회 및 변경 |
| `profile_tools` | `get`, `save`, `reset` | 특정 프로필의 도구 접근 목록 조회·오버라이드 저장·기본값 복원 |
| `tool_spaces` | `list`, `add`, `remove` | Hugging Face Space MCP 도구 목록 조회·설치·제거 |

#### 서버 → 클라이언트 실시간 푸시 알림 (`broadcast_threadsafe`)
- `conversation.activity`: 백엔드 이벤트 원시 reason 전달 (`user_speech_started`, `assistant_audio_delta` 등)
- `conversation.turn`: 웹/모바일 오브 상태를 의미 단위로 전환 (`listening` / `thinking` / `speaking` / `ready`)
- `conversation.transcript`: `{ role, text, final }` 실시간 자막 전달
- `conversation.level`: `{ role, rms, gated }` — 최대 `15 Hz`로 스로틀링해 오브 오디오 미터 애니메이션 구동
- `conversation.phase`: 세션 단계 알림

### 2. FastAPI REST API (`console.py`)
바이너리 스트림이나 OAuth 리다이렉트처럼 HTTP가 적합한 기능은 REST 엔드포인트로 제공합니다.
- **오디오 (`/api/audio/*`)**: `GET /devices`, `POST /select`, `GET/POST /noise_gate` (`AudioDeviceService` 연동).
- **카메라 (`/api/camera/*`)**: `GET /devices`, `POST /select`, `GET /frame` (단일 JPEG), `GET /stream` (`multipart/x-mixed-replace` MJPEG `~15 FPS` 스트림).
- **비전 (`/api/vision/*`)**: `GET/POST /settings` (`VisionConfig`), `POST /test-face` (`Face3DDetector` 단발 테스트 및 3D 좌표 응답).
- **캘린더 (`/api/calendar/*`)**: `GET /status`, `GET /auth-url`, `GET /oauth2callback` (OAuth 완료 HTML + `window.opener.postMessage`), `POST /set-token`, `POST /logout`, `GET /events`.

### 3. Vanilla JS SPA (`static/`)
별도 번들러(Webpack/Vite) 없이 브라우저 네이티브 ES Modules로 동작합니다.
- **`main.js`**: 데스크톱 앱 임베드용 `?theme=dark|light` 처리, 상단 헤더(뒤로가기, Tools, Settings, Personality 배지)와 해시 라우터 연결.
- **`router.js`**: `#/` (대화), `#/personalities` (페르소나 목록), `#/tools` (도구 & Tool Spaces), `#/settings` (연결/비전/캘린더/보이스/상태) 4개 뷰를 전환합니다. 뷰 전환 시 이전 뷰의 `AbortController.abort()`를 호출해 비동기 요청·구독을 정리하고, 편집 중 이탈 방지 `leaveGuard`를 지원합니다.
- **`api.js`**: `/rpc` WebSocket 연결을 공유하며, `subscribers`가 있으면 연결이 끊겨도 `1초` 뒤 자동 재연결합니다. 또한 백엔드 초기화 대기 중 실패를 재시도하는 `untilReady()`(최대 90초, 2초 간격)와 에러 코드 매핑 `ERROR_MESSAGES`를 제공합니다.
- **`views/talk.js` & `orb.js`**: 중앙 오브(Orb)는 `GLOW_BY_STATE` 색상으로 현재 상태(`connecting`, `idle`, `listening`, `thinking`, `speaking`, `muted`, `error`)를 시각화하며, 클릭하면 `setMicMuted`로 마이크를 음소거/해제합니다. 동시에 우측/상단 영역에 `/api/camera/stream` 라이브 프리뷰와 카메라 소스 선택 드롭다운을 제공합니다.

---

## 핵심 포인트 / 주의사항
1. **캐시 무효화 미들웨어 & 프레임워크 라우트 제거**: `main.py`에서 `--ui` 서버를 직접 띄울 때 모든 HTTP 응답에 `Cache-Control: no-store`를 붙여 브라우저의 JS 모듈 캐싱을 막습니다. 또한 `ReachyMiniApp` 프레임워크가 미리 등록해 둔 `/` 및 `/static` 라우트가 UI를 가리지 않도록 `_detach_framework_root_routes()`로 제거한 뒤 마운트합니다.
2. **스레드 경계 안전성**: FastAPI/JSON-RPC 핸들러는 Uvicorn 워커(또는 스레드 풀)에서 실행되므로, 백엔드 핸들러의 `asyncio` 자원을 건드릴 때는 반드시 `PersonalityOps._run_on_loop()` 또는 `tool_settings.apply_tool_change()`처럼 `asyncio.run_coroutine_threadsafe(..., loop)`를 통해 `LocalStream._asyncio_loop`로 넘겨야 합니다.
3. **긴 타임아웃 분리**: `tool_spaces.add` / `remove`는 HF Hub 조회와 MCP 탐색이 포함되므로 일반 RPC(`8000 ms`)보다 긴 `TOOL_SPACE_TIMEOUT_MS = 60000 ms`를 사용합니다.

---

## 학습 체크포인트
1. `console.py`가 `/rpc` JSON-RPC 서버와 일반 FastAPI REST 라우트를 함께 사용하는 기준은 무엇인가요?
2. `static/js/router.js`가 각 뷰 마운트 함수에 `AbortSignal` (`signal`)을 전달하는 이유는 무엇인가요?
3. 웹 UI에서 활성 프로필의 도구를 하나 켜거나 껐을 때 `apply_tool_change()`가 내부적으로 수행하는 두 가지 작업은 무엇인가요?

[← 09. 페르소나 프로필과 프롬프트 조합](09_personalities_and_prompts.md) | [목차](00_README.md) | [다음: 11. 테스트, 시뮬레이션 및 개발 워크플로 →](11_testing_and_dev_workflow.md)
